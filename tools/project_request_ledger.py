"""Append-only request ledger in a dedicated private GitHub repository.

The ledger never holds Project fields, IDs, request bodies, or secrets. All
changes are single immutable records, with a normal non-force fast-forward
against a validated parent. A started record without a terminal one is
uncertain: it is never authority for another execution.
"""
from __future__ import annotations

import base64
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import hashlib
import json
import os
import re
from types import MappingProxyType
import urllib.error
import urllib.request


REPOSITORY = "dj-kata/project-request-ledger"
BRANCH = "project-request-ledger"
REF = "refs/heads/" + BRANCH
API_BASE = "https://api.github.com/repos/" + REPOSITORY
STATES = frozenset(("started", "previewed", "succeeded", "failed", "abandoned", "stale"))
MAX_HISTORY = 10_000
MAX_RESPONSE = 16 * 1024 * 1024
MAX_RECORD = 512
MAX_ID = 2**63 - 1


def ledger_mode(env):
    """An unset mode preserves the existing protected-ledger requirement."""
    mode = env.get("PROJECT_REQUEST_LEDGER_MODE") or "ruleset"
    require(mode in ("ruleset", "free-private-witness"), "LEDGER_MODE_INVALID")
    require(env.get("PROJECT_REQUEST_LEDGER_ISOLATED") == "true",
            "LEDGER_PROTECTION_AND_ISOLATION_REQUIRED")
    if mode == "ruleset":
        require(env.get("PROJECT_REQUEST_LEDGER_PROTECTED") == "true",
                "LEDGER_PROTECTION_AND_ISOLATION_REQUIRED")
        require(not env.get("PROJECT_REQUEST_WITNESS_RECOVERY"),
                "LEDGER_MODE_INVALID")
    else:
        require(env.get("PROJECT_REQUEST_LEDGER_FREE_RISK_ACCEPTED") == "true"
                and env.get("PROJECT_REQUEST_LEDGER_PROTECTED") in (None, "", "false"),
                "LEDGER_FREE_MODE_NOT_APPROVED")
    return mode


class LedgerError(Exception):
    """Only fixed generic codes, never an API payload or credentials."""


def require(ok, code="LEDGER_INVALID"):
    if not ok:
        raise LedgerError(code)


def _sha(value):
    require(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}", value) is not None)
    return value


def _digest(value):
    require(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None)
    return value


def _id(value):
    require(type(value) is int and 0 < value <= MAX_ID)
    return value


def target_key(repository, kind, number):
    """Private, canonical target key for the explicitly allowed public refs."""
    require(repository in ("dj-kata/dev-workflow", "dj-kata/sdvx_helper"),
            "LEDGER_TARGET_INVALID")
    return _canonical_target_key(repository, kind, number)


def _canonical_target_key(repository, kind, number):
    """Wire encoding only. Callers must enforce their own repository scope."""
    require(kind in ("issue", "pr") and type(number) is int and 0 < number <= 2**31 - 1,
            "LEDGER_TARGET_INVALID")
    return hashlib.sha256(json.dumps([repository, kind, number],
                                    separators=(",", ":")).encode("ascii")).hexdigest()


def canonical_created_at(value):
    require(isinstance(value, datetime) and value.tzinfo is not None,
            "LEDGER_CREATED_AT_INVALID")
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _created_at(value):
    require(type(value) is str and re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z", value),
        "LEDGER_CREATED_AT_INVALID")
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
        require(canonical_created_at(parsed) == value, "LEDGER_CREATED_AT_INVALID")
    except ValueError:
        raise LedgerError("LEDGER_CREATED_AT_INVALID") from None
    return value


@dataclass(frozen=True, repr=False)
class Record:
    request_id: int
    digest: str
    run_id: int
    state: str
    recovery_run_id: int | None = None
    target_key: str | None = None
    request_created_at: str | None = None
    apply: bool | None = None

    def __post_init__(self):
        _id(self.request_id)
        _digest(self.digest)
        _id(self.run_id)
        require(isinstance(self.state, str) and self.state in STATES)
        _digest(self.target_key)
        _created_at(self.request_created_at)
        require(type(self.apply) is bool, "LEDGER_APPLY_MODE_INVALID")
        require(self.state != "succeeded" or self.apply, "LEDGER_APPLY_MODE_INVALID")
        require(self.state != "previewed" or not self.apply, "LEDGER_APPLY_MODE_INVALID")
        if self.state == "abandoned":
            _id(self.recovery_run_id)
        else:
            require(self.recovery_run_id is None)

    @property
    def order(self):
        # Canonical fixed-width UTC timestamp compares lexically; comment
        # numeric id disambiguates same-second requests.
        return self.request_created_at, self.request_id

    @property
    def path(self):
        kind = "started" if self.state == "started" else "terminal"
        return f"requests/{self.request_id}/{kind}.json"

    def encode(self):
        value = {
            "schema": 2, "request_id": self.request_id, "digest": self.digest,
            "run_id": self.run_id, "state": self.state, "target_key": self.target_key,
            "request_created_at": self.request_created_at, "apply": self.apply,
        }
        if self.recovery_run_id is not None:
            value["recovery_run_id"] = self.recovery_run_id
        return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")

    @classmethod
    def decode(cls, raw):
        try:
            require(isinstance(raw, bytes) and len(raw) <= MAX_RECORD)
            value = json.loads(raw)
            fields = {"schema", "request_id", "digest", "run_id", "state",
                      "target_key", "request_created_at", "apply"}
            # v1 has no target/order metadata; processing it as empty would
            # make old successful requests invisible. No live v1 activation
            # was approved; fail closed on any unorderable legacy record.
            require(type(value) is dict and set(value) in (fields, fields | {"recovery_run_id"})
                    and type(value["schema"]) is int and value["schema"] == 2)
            record = cls(value["request_id"], value["digest"], value["run_id"], value["state"],
                         value.get("recovery_run_id"), value["target_key"],
                         value["request_created_at"], value["apply"])
            # Reject duplicate keys, alternative numeric forms, extra fields,
            # noncanonical encodings and any hidden/non-ledger data.
            require(raw == record.encode())
            return record
        except (ValueError, TypeError, KeyError, UnicodeError, LedgerError):
            raise LedgerError("LEDGER_RECORD_INVALID") from None


@dataclass(frozen=True, repr=False)
class Commit:
    sha: str
    tree: str
    parents: tuple
    # Each file entry is (path, status, blob sha); parent diff, not working tree.
    files: tuple


@dataclass(frozen=True, repr=False)
class Snapshot:
    head: str
    tree: str
    ancestry: frozenset
    blobs: dict = field(repr=False)
    started: dict = field(repr=False)
    terminal: dict = field(repr=False)
    history: tuple = field(repr=False)
    operations: dict = field(repr=False)


def _same_request(a, b):
    return (a.request_id, a.digest, a.target_key, a.request_created_at, a.apply) == (
        b.request_id, b.digest, b.target_key, b.request_created_at, b.apply)


def _advance_orders(applied, fences, record):
    if record.state == "succeeded":
        applied[record.target_key] = max(applied.get(record.target_key, record.order), record.order)
    if record.state == "succeeded" or record.state == "abandoned" and record.apply:
        # An abandoned apply may have changed Project fields. This is a
        # conservative safety fence, NOT a confirmed applied watermark.
        fences[record.target_key] = max(fences.get(record.target_key, record.order), record.order)


def _orders(terminal):
    applied, fences = {}, {}
    for record in terminal.values():
        _advance_orders(applied, fences, record)
    return applied, fences


def _is_stale(fences, record):
    return record.target_key in fences and record.order <= fences[record.target_key]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class GitHubLedgerAPI:
    """Fixed GitHub REST Git-data operations, with a separate private-repo token."""

    record_type = Record
    repository = REPOSITORY
    branch = BRANCH

    def __init__(self, token, repository_id, *, opener=None):
        require(isinstance(token, str) and token and not any(c.isspace() for c in token),
                "LEDGER_TOKEN_MISSING_OR_INVALID")
        self._token = token
        self._repository_id = _id(repository_id)
        self._opener = opener or urllib.request.build_opener(_NoRedirect())
        self._git_workspace = None
        self.budget_observer = None

    def _verify_repository(self):
        # The repository name alone is not durable identity (delete/recreate
        # and rename are possible). Verify the owner-pinned numeric ID and
        # private visibility before any object/ref operation, including writes.
        value, _ = self._raw_call("GET", "")
        try:
            require(_id(value["id"]) == self._repository_id
                    and value["full_name"] == self.repository
                    and value["private"] is True and value["visibility"] == "private",
                    "LEDGER_REPOSITORY_IDENTITY_MISMATCH")
        except (KeyError, TypeError):
            raise LedgerError("LEDGER_REPOSITORY_IDENTITY_MISMATCH") from None

    def _call(self, method, path, payload=None):
        self._verify_repository()
        return self._raw_call(method, path, payload)

    def _raw_call(self, method, path, payload=None, *, before_send=None):
        request = urllib.request.Request(
            ("https://api.github.com/repos/" + self.repository) + path,
            data=None if payload is None else json.dumps(payload).encode(),
            headers={"Authorization": "Bearer " + self._token,
                     "Accept": "application/vnd.github+json",
                     "Content-Type": "application/json",
                     "X-GitHub-Api-Version": "2022-11-28",
                     "User-Agent": "dev-workflow-request-ledger"},
            method=method,
        )
        # No blind mutation retry, especially for the final branch update.
        if before_send is not None:
            before_send()
        try:
            with self._opener.open(request, timeout=20) as response:
                if self.budget_observer is not None:
                    self.budget_observer(response.headers)
                raw = response.read(MAX_RESPONSE + 1)
                require(len(raw) <= MAX_RESPONSE, "LEDGER_RESPONSE_INVALID")
                value = json.loads(raw)
                require(type(value) is dict, "LEDGER_RESPONSE_INVALID")
                return value, response.headers.get("Link")
        except LedgerError:
            raise
        except (OSError, ValueError, TypeError, urllib.error.URLError):
            raise LedgerError("LEDGER_API_FAILED") from None

    def head(self):
        value, _ = self._call("GET", "/git/ref/heads/" + self.branch)
        try:
            require(value["ref"] == "refs/heads/" + self.branch and value["object"]["type"] == "commit")
            return _sha(value["object"]["sha"])
        except (KeyError, TypeError):
            raise LedgerError("LEDGER_REF_INVALID") from None

    @contextmanager
    def reader(self, head):
        try:
            from .project_request_git import GitHistoryWorkspace
        except ImportError:
            from project_request_git import GitHistoryWorkspace
        if self._git_workspace is None:
            self._git_workspace = GitHistoryWorkspace(repository=self.repository, branch=self.branch)
        try:
            with self._git_workspace.reader(self, head) as reader:
                yield reader
        except BaseException:
            self.close()
            raise

    def close(self):
        workspace, self._git_workspace = self._git_workspace, None
        if workspace is not None:
            workspace.close()

    def commit(self, sha):
        value, link = self._call("GET", "/commits/" + _sha(sha) + "?per_page=2")
        try:
            require(value["sha"] == sha and not link)
            files = value["files"]
            parents = value["parents"]
            require(isinstance(files, list) and len(files) <= 1 and isinstance(parents, list))
            entries = []
            for item in files:
                # The exact one-file append is checked again in the ledger.
                require(type(item) is dict and "previous_filename" not in item)
                entries.append((item["filename"], item["status"], _sha(item["sha"])))
            return Commit(sha, _sha(value["commit"]["tree"]["sha"]),
                          tuple(_sha(p["sha"]) for p in parents), tuple(entries))
        except (KeyError, TypeError, ValueError):
            raise LedgerError("LEDGER_COMMIT_INVALID") from None

    def tree(self, sha):
        value, _ = self._call("GET", "/git/trees/" + _sha(sha) + "?recursive=1")
        try:
            require(value["sha"] == sha and value["truncated"] is False
                    and type(value["tree"]) is list)
            paths = set()
            dirs = set()
            blobs = {}
            for entry in value["tree"]:
                path = entry["path"]
                require(isinstance(path, str) and path not in paths)
                paths.add(path)
                entry_sha = _sha(entry["sha"])
                if entry["mode"] == "040000" and entry["type"] == "tree":
                    dirs.add(path)
                elif entry["mode"] == "100644" and entry["type"] == "blob":
                    blobs[path] = entry_sha
                else:
                    raise LedgerError("LEDGER_TREE_INVALID")
            expected_dirs = {part for path in blobs for part in (
                path.split("/")[0], "/".join(path.split("/")[:2]))}
            require(dirs == expected_dirs)
            return blobs
        except (KeyError, TypeError):
            raise LedgerError("LEDGER_TREE_INVALID") from None

    def blob(self, sha):
        value, _ = self._call("GET", "/git/blobs/" + _sha(sha))
        try:
            require(value["sha"] == sha and value["encoding"] == "base64"
                    and isinstance(value["content"], str)
                    and type(value["size"]) is int and 0 <= value["size"] <= MAX_RECORD)
            # GitHub wraps base64 with newlines.
            encoded = value["content"].replace("\n", "").replace("\r", "")
            raw = base64.b64decode(encoded, validate=True)
            require(len(raw) == value["size"])
            return raw
        except (KeyError, TypeError, ValueError):
            raise LedgerError("LEDGER_BLOB_INVALID") from None

    def create_tree(self, base, path, raw):
        # Record-created paths and bytes only.
        record = self.record_type.decode(raw)
        require(record.path == path)
        value, _ = self._call("POST", "/git/trees", {
            "base_tree": _sha(base),
            "tree": [{"path": path, "mode": "100644", "type": "blob",
                      "content": raw.decode("ascii")}],
        })
        return _sha(value.get("sha"))

    def create_commit(self, parent, tree):
        value, _ = self._call("POST", "/git/commits", {
            "message": "Append project request ledger record",
            "tree": _sha(tree), "parents": [_sha(parent)],
        })
        return _sha(value.get("sha"))

    def advance(self, commit, *, before_send=None):
        path = "/git/refs/heads/" + self.branch
        payload = {"sha": _sha(commit), "force": False}
        if before_send is None:
            value, _ = self._call("PATCH", path, payload)
        else:
            # Recovery must check approval after the potentially slow identity
            # check and again at the actual transport-send boundary.
            self._verify_repository()
            value, _ = self._raw_call("PATCH", path, payload, before_send=before_send)
        try:
            require(value["ref"] == "refs/heads/" + self.branch and value["object"]["type"] == "commit"
                    and value["object"]["sha"] == commit, "LEDGER_REF_READBACK_INVALID")
        except (KeyError, TypeError):
            raise LedgerError("LEDGER_REF_READBACK_INVALID") from None


class Ledger:
    """Validate complete linear history from a trusted owner-provided anchor."""

    def __init__(self, api, anchor, checkpoint=None):
        self.api = api
        self.anchor = _sha(anchor)
        self.checkpoint = None if checkpoint is None else _sha(checkpoint)
        # In-memory verified prefix only; never use caches/artifacts as ledger.
        self._verified = None

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        mode = ledger_mode(env)
        if mode == "free-private-witness":
            try:
                from .project_request_witness import WitnessLedger
            except ImportError:
                from project_request_witness import WitnessLedger
            return WitnessLedger.from_env(env)
        require(env.get("PROJECT_REQUEST_LEDGER_PROTECTED") == "true"
                and env.get("PROJECT_REQUEST_LEDGER_ISOLATED") == "true",
                "LEDGER_PROTECTION_AND_ISOLATION_REQUIRED")
        identity = env.get("PROJECT_REQUEST_LEDGER_REPOSITORY_ID", "")
        require(isinstance(identity, str) and re.fullmatch(r"[1-9][0-9]{0,18}", identity),
                "LEDGER_REPOSITORY_ID_INVALID")
        return cls(GitHubLedgerAPI(env.get("PROJECT_REQUEST_LEDGER_TOKEN", ""), int(identity)),
                   env.get("PROJECT_REQUEST_LEDGER_ANCHOR", ""),
                   env.get("PROJECT_REQUEST_LEDGER_CHECKPOINT") or None)

    def close(self):
        closer = getattr(self.api, "close", None)
        if closer is not None:
            closer()

    def read(self):
        head = _sha(self.api.head())
        previous = self._verified
        # The REST head still verifies repository identity on every read.
        # Only a previously validated immutable SHA can bypass a new fetch.
        if previous is not None and head == previous.head:
            return previous
        factory = getattr(self.api, "reader", None)
        with factory(head) if factory is not None else nullcontext(self.api) as reader:
            return self._read_history(reader, head, previous)

    def _read_history(self, reader, head, previous):
        base = self.anchor if previous is None else previous.head
        commits = []
        seen = set()
        current = head
        while current != base:
            require(current not in seen and len(seen) < MAX_HISTORY,
                    "LEDGER_HISTORY_INVALID")
            seen.add(current)
            value = reader.commit(current)
            require(value.sha == current and len(value.parents) == 1,
                    "LEDGER_HISTORY_ROLLBACK_OR_TAMPER")
            require(len(value.files) == 1, "LEDGER_HISTORY_TAMPER")
            commits.append(value)
            current = _sha(value.parents[0])
        if previous is None:
            origin = reader.commit(base)
            require(origin.sha == base and not origin.parents and not origin.files
                    and not reader.tree(origin.tree), "LEDGER_ANCHOR_INVALID")
            ancestry = {base}
            blobs, started, terminal = {}, {}, {}
            tree = origin.tree
            history, operations = [base], {}
        else:
            ancestry = set(previous.ancestry)
            blobs, started, terminal = (dict(previous.blobs), dict(previous.started),
                                        dict(previous.terminal))
            tree = previous.tree
            history, operations = list(previous.history), dict(previous.operations)
        require(len(ancestry) + len(commits) <= MAX_HISTORY + 1,
                "LEDGER_HISTORY_LIMIT")
        if self.checkpoint is not None:
            require(self.checkpoint in ancestry or self.checkpoint in seen,
                    "LEDGER_CHECKPOINT_NOT_REACHED")
        applied, fences = _orders(terminal)
        for value in reversed(commits):
            path, status, blob = value.files[0]
            require(status == "added" and isinstance(path, str) and path not in blobs,
                    "LEDGER_HISTORY_TAMPER")
            raw = reader.blob(_sha(blob))
            require(type(raw) is bytes and hashlib.sha1(
                b"blob " + str(len(raw)).encode("ascii") + b"\0" + raw).hexdigest() == blob,
                "LEDGER_BLOB_HASH_MISMATCH")
            record = Record.decode(raw)
            require(path == record.path, "LEDGER_RECORD_PATH_INVALID")
            if record.state in ("started", "stale"):
                require(record.request_id not in started and record.request_id not in terminal,
                        "LEDGER_DUPLICATE_CLAIM")
                require(not set(started) - set(terminal), "LEDGER_CONCURRENT_CLAIMS")
                stale = _is_stale(fences, record)
                require(stale == (record.state == "stale"), "LEDGER_REQUEST_ORDER_INVALID")
                if stale:
                    terminal[record.request_id] = record
                else:
                    started[record.request_id] = record
            else:
                original = started.get(record.request_id)
                require(original is not None and record.request_id not in terminal
                        and _same_request(original, record) and original.run_id == record.run_id,
                        "LEDGER_TERMINAL_MISMATCH")
                terminal[record.request_id] = record
                _advance_orders(applied, fences, record)
            blobs[path] = blob
            ancestry.add(value.sha)
            history.append(value.sha)
            operations[value.sha] = (record.state, record.recovery_run_id or record.run_id, record.request_id)
            tree = value.tree
        # Check actual tip tree against *every* immutable historical record.
        # A changed/deleted file, hidden path, symlink or truncated tree fails.
        require(reader.tree(_sha(tree)) == blobs, "LEDGER_TREE_TAMPER")
        snapshot = Snapshot(head, tree, frozenset(ancestry), MappingProxyType(blobs),
                            MappingProxyType(started), MappingProxyType(terminal), tuple(history),
                            MappingProxyType(operations))
        self._verified = snapshot
        return snapshot

    def _append(self, snapshot, record):
        require(record.path not in snapshot.blobs, "LEDGER_DUPLICATE_RECORD")
        # MAX_HISTORY excludes the empty anchor. Every record adds exactly
        # one commit; a new started record must also leave room for its
        # eventual terminal (including owner-authorized abandonment).
        # Check the same verified snapshot used as the CAS parent before
        # creating even dangling Git objects. Competing valid writers
        # cannot consume the reservation: the orphan hold blocks new
        # claims/stale receipts, and non-force advance rejects stale parents.
        needed = 2 if record.state == "started" else 1
        require(len(snapshot.ancestry) - 1 + needed <= MAX_HISTORY,
                "LEDGER_CAPACITY_INSUFFICIENT")
        self._append_record(snapshot, record)

    def _append_record(self, snapshot, record):
        tree = _sha(self.api.create_tree(snapshot.tree, record.path, record.encode()))
        commit = _sha(self.api.create_commit(snapshot.head, tree))
        # A different writer's child commit is not an ancestor of ours.
        # GitHub's normal non-force ref advance rejects that concurrent race.
        # No mutation attempted by the caller until verified readback.
        self.api.advance(commit)
        verified = self.read()
        require(commit in verified.ancestry, "LEDGER_APPEND_NOT_VERIFIED")
        observed = (verified.started if record.state == "started" else verified.terminal)
        require(observed.get(record.request_id) == record, "LEDGER_APPEND_NOT_VERIFIED")
        if record.state == "started":
            require(record.request_id not in verified.terminal, "LEDGER_ALREADY_TERMINAL")

    def replay_status(self, request_id, digest, *, target_key, request_created_at, apply):
        """Verified in-process receipt lookup; not a mutation authorization.

        Worker calls this only after unresolved()/read() authenticated the
        current ledger. A later write still performs full head/CAS checks.
        """
        probe = Record(request_id, digest, 1, "started", target_key=target_key,
                       request_created_at=request_created_at, apply=apply)
        snapshot = self._verified if self._verified is not None else self.read()
        existing = snapshot.started.get(request_id) or snapshot.terminal.get(request_id)
        if existing is None:
            return "UNKNOWN"
        if not _same_request(existing, probe):
            return "DIGEST_CONFLICT"
        if request_id in snapshot.terminal:
            return "REPLAY_TERMINAL"
        return "UNCERTAIN_STARTED"

    def _new_claim_blocked(self, record):
        return False

    def claim(self, request_id, digest, run_id, *, target_key, request_created_at, apply):
        """Claim a request or append an immutable stale rejection before API access."""
        record = Record(request_id, digest, run_id, "started", target_key=target_key,
                        request_created_at=request_created_at, apply=apply)
        snapshot = self.read()
        original = snapshot.started.get(record.request_id) or snapshot.terminal.get(record.request_id)
        if original is not None:
            if not _same_request(original, record):
                return "DIGEST_CONFLICT"
            if record.request_id in snapshot.terminal:
                return "REPLAY_TERMINAL"
            return "UNCERTAIN_STARTED"
        if self._new_claim_blocked(record):
            return "ABORTED_REQUEST"
        # The controller checks unresolved claims before processing, but a
        # different run may claim between that check and ours. Re-check on
        # the same validated parent that is used for the CAS.
        if set(snapshot.started) - set(snapshot.terminal):
            return "UNRESOLVED_OTHER"
        _, fences = _orders(snapshot.terminal)
        if _is_stale(fences, record):
            # A single terminal receipt makes rejection durable without a
            # started orphan or access to the Project API.
            self._append(snapshot, replace(record, state="stale"))
            return "STALE_ORDER"
        self._append(snapshot, record)
        return "CLAIMED"

    def finish(self, request_id, digest, run_id, state):
        """Append a terminal state only for the original, verified claimant."""
        require(state in ("previewed", "succeeded", "failed"),
                "LEDGER_TERMINAL_REQUIRED")
        _id(request_id)
        _digest(digest)
        _id(run_id)
        snapshot = self.read()
        original = snapshot.started.get(request_id)
        require(original is not None and original.digest == digest
                and original.run_id == run_id, "LEDGER_CLAIM_MISMATCH")
        record = replace(original, state=state)
        existing = snapshot.terminal.get(record.request_id)
        if existing is not None:
            require(existing == record, "LEDGER_TERMINAL_MISMATCH")
            return "REPLAY_TERMINAL"
        self._append(snapshot, record)
        return "FINISHED"


    def unresolved(self):
        """All orphaned claims, even when their original comment was removed."""
        snapshot = self.read()
        return tuple((request_id, record.digest, record.run_id)
                     for request_id, record in sorted(snapshot.started.items())
                     if request_id not in snapshot.terminal)

    def abandon(self, request_id, digest, *, recovery_run_id):
        """Record owner-authorized uncertainty resolution without executing Project.

        The ingress controller must authenticate the independent owner recovery
        request and require a manual Project recheck first. This storage
        transition does not assert that the original mutation succeeded.
        """
        _id(request_id)
        _digest(digest)
        _id(recovery_run_id)
        snapshot = self.read()
        original = snapshot.started.get(request_id)
        require(original is not None and original.digest == digest
                and original.run_id != recovery_run_id, "LEDGER_CLAIM_MISMATCH")
        # Abandon carries both the original claim and the separately approved
        # recovery run. It is not a second claim or permission to replay.
        record = replace(original, state="abandoned", recovery_run_id=recovery_run_id)
        existing = snapshot.terminal.get(request_id)
        if existing is not None:
            require(existing == record, "LEDGER_TERMINAL_MISMATCH")
            return "REPLAY_TERMINAL"
        self._append(snapshot, record)
        return "FINISHED"
