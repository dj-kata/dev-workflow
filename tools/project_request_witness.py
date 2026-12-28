"""Independent, private witness for GitHub Free installations.

The witness is not an authorization source. Only the running trusted worker
may create an L commit and advance it following its own fresh prepare.
Recovery can abort an unmoved L or finalize an already validated L; it never
advances L and never calls Project. Public output must remain generic.
"""
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
import hashlib
from enum import Enum
import json
import re
from types import MappingProxyType
import urllib.error
import urllib.request

try:
    from .project_request_ledger import (GitHubLedgerAPI, Ledger, LedgerError, STATES,
        MAX_RECORD, MAX_HISTORY, REPOSITORY, _id, _sha, require, ledger_mode, _NoRedirect)
    from .project_request_git import WITNESS_REPOSITORY, WITNESS_BRANCH
except ImportError:
    from project_request_ledger import (GitHubLedgerAPI, Ledger, LedgerError, STATES,
        MAX_RECORD, MAX_HISTORY, REPOSITORY, _id, _sha, require, ledger_mode, _NoRedirect)
    from project_request_git import WITNESS_REPOSITORY, WITNESS_BRANCH

MAX_WITNESS_HISTORY = MAX_HISTORY


def epoch(value):
    require(type(value) is str and re.fullmatch(r"[0-9a-f]{32}", value),
            "WITNESS_EPOCH_INVALID")
    return value


def identity(env, name):
    value = env.get(name, "")
    require(type(value) is str and re.fullmatch(r"[1-9][0-9]{0,18}", value),
            "WITNESS_ID_INVALID")
    return _id(int(value))


@dataclass(frozen=True, repr=False)
class WitnessRecord:
    sequence: int
    epoch: str
    ledger_id: int
    ledger_anchor: str
    previous: str
    planned: str
    operation: str
    origin_run_id: int
    phase: str
    recovery_run_id: int | None = None
    request_key: str = ""

    def __post_init__(self):
        _id(self.sequence)
        epoch(self.epoch)
        _id(self.ledger_id)
        _sha(self.ledger_anchor)
        _sha(self.previous)
        _sha(self.planned)
        require(self.previous != self.planned and self.operation in STATES
                and self.phase in ("prepare", "finalize", "abort"), "WITNESS_RECORD_INVALID")
        _id(self.origin_run_id)
        require(type(self.request_key) is str and re.fullmatch(r"[0-9a-f]{64}", self.request_key),
                "WITNESS_RECORD_INVALID")
        if self.recovery_run_id is not None:
            require(self.phase != "prepare"
                    and _id(self.recovery_run_id) != self.origin_run_id, "WITNESS_RECORD_INVALID")
        require(self.phase != "abort" or self.recovery_run_id is not None,
                "WITNESS_RECORD_INVALID")

    @property
    def path(self):
        # Same strict one-file immutable tree shape as L, different schema.
        return f"requests/{self.sequence}/terminal.json"

    def encode(self):
        value = {"schema": 2, **self.__dict__}
        return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")

    @classmethod
    def decode(cls, raw):
        try:
            require(type(raw) is bytes and len(raw) <= MAX_RECORD)
            value = json.loads(raw)
            require(type(value) is dict and type(value.get("schema")) is int
                    and value.pop("schema") == 2)
            record = cls(**value)
            require(record.encode() == raw, "WITNESS_RECORD_INVALID")
            return record
        except (TypeError, KeyError, ValueError, RecursionError):
            raise LedgerError("WITNESS_RECORD_INVALID") from None


def request_key(request_id):
    # Negative-only fence. A public comment ID hash is not secret anonymity.
    # Never use the W fingerprint as proof of a request, an approval or a receipt.
    return hashlib.sha256(b"dev-workflow-witness-abort-v2\0" +
                          str(_id(request_id)).encode("ascii")).hexdigest()


class ProbeFailure(Enum):
    SCOPE = "scope"
    AUTHENTICATION = "authentication"
    FORBIDDEN = "forbidden"
    TRANSPORT = "transport"


class WriterSeparationError(LedgerError):
    """Fixed classification; no token, target, response or exception text."""

    def __init__(self, *, automatic, reason, cross_access=False):
        super().__init__("WITNESS_TOKEN_CROSS_ACCESS" if cross_access
                         else "WITNESS_TOKEN_SCOPE_UNVERIFIED")
        self.automatic = automatic
        self.reason = reason


def verify_writer_separation(env, *, opener=None):
    """Negative cross-access probe. Owner still verifies scopes/settings.

    A hidden private repository is returned as 404. Do not accept 403
    (rate-limit or other ambiguous error), redirects, or transport failure.
    The dedicated writer identity/visibility checks still run on positive
    access through each ledger's own client.
    """
    opener = opener or urllib.request.build_opener(_NoRedirect())
    pairs = [("PROJECT_REQUEST_LEDGER_TOKEN", WITNESS_REPOSITORY),
             ("PROJECT_REQUEST_WITNESS_TOKEN", REPOSITORY)]
    for token_name in ("GITHUB_TOKEN", "PROJECT_TOKEN"):
        pairs += [(token_name, repo) for repo in (REPOSITORY, WITNESS_REPOSITORY)]
    for token_name, repo in pairs:
        automatic = token_name == "GITHUB_TOKEN"
        try:
            request = urllib.request.Request("https://api.github.com/repos/" + repo,
                headers={"Authorization": "Bearer " + env[token_name],
                         "Accept": "application/vnd.github+json",
                         "X-GitHub-Api-Version": "2022-11-28"}, method="GET")
            with opener.open(request, timeout=20):
                raise WriterSeparationError(automatic=automatic, reason=ProbeFailure.SCOPE,
                                            cross_access=True)
        except urllib.error.HTTPError as exc:
            code = exc.code
            exc.close()
            if code != 404:
                reason = {401: ProbeFailure.AUTHENTICATION,
                          403: ProbeFailure.FORBIDDEN}.get(code, ProbeFailure.SCOPE)
                raise WriterSeparationError(automatic=automatic, reason=reason) from None
        except (OSError, ValueError, urllib.error.URLError):
            raise WriterSeparationError(automatic=automatic,
                                        reason=ProbeFailure.TRANSPORT) from None


class GitHubWitnessAPI(GitHubLedgerAPI):
    repository = WITNESS_REPOSITORY
    branch = WITNESS_BRANCH
    record_type = WitnessRecord


@dataclass(frozen=True, repr=False)
class WitnessSnapshot:
    head: str
    tree: str
    ancestry: frozenset
    blobs: dict = field(repr=False)
    finalized: tuple = field(repr=False)
    pending: WitnessRecord | None = field(repr=False)
    aborted: frozenset = field(repr=False)


class Witness:
    """Validate all immutable W records, including each ordered L transition."""
    def __init__(self, api, anchor, *, ledger_id, ledger_anchor, generation, checkpoint=None):
        self.api = api
        self.anchor = _sha(anchor)
        self.ledger_id = _id(ledger_id)
        self.ledger_anchor = _sha(ledger_anchor)
        self.generation = epoch(generation)
        self.checkpoint = None if checkpoint is None else _sha(checkpoint)
        self._verified = None

    def close(self):
        closer = getattr(self.api, "close", None)
        if closer:
            closer()

    def read(self):
        head = _sha(self.api.head())
        previous = self._verified
        if previous is not None and previous.head == head:
            return previous
        base = self.anchor if previous is None else previous.head
        factory = getattr(self.api, "reader", None)
        with factory(head) if factory else nullcontext(self.api) as reader:
            chain = []
            seen = set()
            current = head
            while current != base:
                require(current not in seen and len(seen) < MAX_WITNESS_HISTORY,
                        "WITNESS_HISTORY_INVALID")
                seen.add(current)
                commit = reader.commit(current)
                require(commit.sha == current and len(commit.parents) == 1
                        and len(commit.files) == 1, "WITNESS_HISTORY_INVALID")
                chain.append(commit)
                current = _sha(commit.parents[0])
            if previous is None:
                origin = reader.commit(base)
                require(origin.sha == base and not origin.parents and not origin.files
                        and not reader.tree(origin.tree), "WITNESS_ANCHOR_INVALID")
                ancestry, blobs, finalized, pending, tree, aborted = {base}, {}, [], None, origin.tree, set()
            else:
                ancestry, blobs, finalized, pending, tree, aborted = (
                    set(previous.ancestry), dict(previous.blobs), list(previous.finalized),
                    previous.pending, previous.tree, set(previous.aborted))
            require(len(ancestry) + len(chain) <= MAX_WITNESS_HISTORY + 1,
                    "WITNESS_HISTORY_LIMIT")
            require(self.checkpoint is None or self.checkpoint in ancestry or self.checkpoint in seen,
                    "WITNESS_CHECKPOINT_NOT_REACHED")
            for commit in reversed(chain):
                path, status, blob = commit.files[0]
                require(status == "added" and path not in blobs, "WITNESS_HISTORY_INVALID")
                raw = reader.blob(_sha(blob))
                require(type(raw) is bytes and hashlib.sha1(
                    b"blob " + str(len(raw)).encode("ascii") + b"\0" + raw).hexdigest() == blob,
                    "WITNESS_BLOB_HASH_MISMATCH")
                record = WitnessRecord.decode(raw)
                require(record.sequence == len(ancestry) and path == record.path
                        and record.epoch == self.generation and record.ledger_id == self.ledger_id
                        and record.ledger_anchor == self.ledger_anchor, "WITNESS_RECORD_INVALID")
                last = finalized[-1].planned if finalized else self.ledger_anchor
                require(record.previous == last, "WITNESS_TRANSITION_INVALID")
                if record.phase == "prepare":
                    require(pending is None, "WITNESS_CONCURRENT_PREPARE")
                    pending = record
                else:
                    require(pending is not None and replace(record, sequence=pending.sequence,
                        phase="prepare", recovery_run_id=None) == pending, "WITNESS_TRANSITION_INVALID")
                    if record.phase == "finalize":
                        finalized.append(record)
                    elif record.operation in ("started", "stale"):
                        aborted.add(record.request_key)
                    pending = None
                ancestry.add(commit.sha)
                blobs[path] = blob
                tree = commit.tree
            require(reader.tree(_sha(tree)) == blobs, "WITNESS_TREE_INVALID")
        result = WitnessSnapshot(head, tree, frozenset(ancestry), MappingProxyType(blobs), tuple(finalized), pending, frozenset(aborted))
        self._verified = result
        return result

    @staticmethod
    def reserve(snapshot, count):
        require(len(snapshot.ancestry)-1 + count <= MAX_WITNESS_HISTORY,
                "WITNESS_CAPACITY_INSUFFICIENT")

    def append(self, snapshot, record, *, before_advance=None):
        self.reserve(snapshot, 2 if record.phase == "prepare" else 1)
        require(record.sequence == len(snapshot.ancestry), "WITNESS_SEQUENCE_INVALID")
        require(self.read().head == snapshot.head, "WITNESS_HEAD_CHANGED")
        tree = _sha(self.api.create_tree(snapshot.tree, record.path, record.encode()))
        commit = _sha(self.api.create_commit(snapshot.head, tree))
        if before_advance is None:
            self.api.advance(commit)
        else:
            self.api.advance(commit, before_send=before_advance)
        verified = self.read()
        # Require exact ref, not merely a prefix. Never authorize side effects
        # on a raced or unknown readback.
        require(verified.head == commit, "WITNESS_APPEND_NOT_VERIFIED")
        return verified


def _time(value):
    try:
        require(type(value) is str and re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z", value),
            "WITNESS_RECOVERY_INVALID")
        return datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError:
        raise LedgerError("WITNESS_RECOVERY_INVALID") from None


@dataclass(frozen=True, repr=False)
class Recovery:
    epoch: str
    witness_head: str
    ledger_head: str
    planned_commit: str
    operation: str
    origin_run_id: int
    action: str
    not_before: datetime
    expires_at: datetime

    @classmethod
    def parse(cls, raw):
        def pairs(items):
            obj = {}
            for k, v in items:
                require(k not in obj, "WITNESS_RECOVERY_INVALID")
                obj[k] = v
            return obj
        try:
            require(type(raw) is str and len(raw) <= 4096, "WITNESS_RECOVERY_INVALID")
            obj = json.loads(raw, object_pairs_hook=pairs)
            require(type(obj) is dict and type(obj.get("version")) is int
                    and obj.pop("version") == 1, "WITNESS_RECOVERY_INVALID")
            obj["not_before"], obj["expires_at"] = _time(obj["not_before"]), _time(obj["expires_at"])
            val = cls(**obj)
            epoch(val.epoch)
            for sha in (val.witness_head, val.ledger_head, val.planned_commit):
                _sha(sha)
            _id(val.origin_run_id)
            require(val.operation in STATES and val.action in ("abort", "finalize")
                    and val.not_before < val.expires_at <= val.not_before + timedelta(days=1),
                    "WITNESS_RECOVERY_INVALID")
            return val
        except (TypeError, KeyError, ValueError, RecursionError):
            raise LedgerError("WITNESS_RECOVERY_INVALID") from None


class WitnessLedger(Ledger):
    def __init__(self, api, anchor, witness, checkpoint=None):
        super().__init__(api, anchor, checkpoint)
        self.witness = witness

    @classmethod
    def from_env(cls, env):
        require(ledger_mode(env) == "free-private-witness", "LEDGER_MODE_INVALID")
        lid = identity(env, "PROJECT_REQUEST_LEDGER_REPOSITORY_ID")
        wid = identity(env, "PROJECT_REQUEST_WITNESS_REPOSITORY_ID")
        require(lid != wid, "WITNESS_ID_INVALID")
        lt = env.get("PROJECT_REQUEST_LEDGER_TOKEN", "")
        wt = env.get("PROJECT_REQUEST_WITNESS_TOKEN", "")
        require(lt != wt, "WITNESS_TOKEN_NOT_SEPARATE")
        anchor = env.get("PROJECT_REQUEST_LEDGER_ANCHOR", "")
        witness = Witness(GitHubWitnessAPI(wt, wid), env.get("PROJECT_REQUEST_WITNESS_ANCHOR", ""),
                    ledger_id=lid, ledger_anchor=anchor, generation=env.get("PROJECT_REQUEST_WITNESS_EPOCH", ""),
                    checkpoint=env.get("PROJECT_REQUEST_WITNESS_CHECKPOINT") or None)
        return cls(GitHubLedgerAPI(lt, lid), anchor, witness,
                   env.get("PROJECT_REQUEST_LEDGER_CHECKPOINT") or None)

    def close(self):
        try:
            super().close()
        finally:
            self.witness.close()

    def pair(self, *, allow_pending=False):
        l = super().read()
        w = self.witness.read()
        expected = (self.anchor,) + tuple(r.planned for r in w.finalized)
        def matches(record):
            operation = l.operations.get(record.planned)
            return (operation is not None and operation[:2] == (record.operation, record.origin_run_id)
                    and request_key(operation[2]) == record.request_key)
        for r in w.finalized:
            require(matches(r), "WITNESS_LEDGER_OPERATION_MISMATCH")
        # Validate exact ordered history, not merely the current tip.
        if w.pending is not None:
            require(allow_pending, "WITNESS_PENDING_GLOBAL_HOLD")
            p = w.pending
            if l.head == p.planned:
                require(matches(p), "WITNESS_LEDGER_OPERATION_MISMATCH")
                expected += (p.planned,)
        require(l.history == expected, "WITNESS_LEDGER_HISTORY_MISMATCH")
        # Detect changes during the independent reads. There is no cross-repo
        # atomic lock; an owner or both writers can defeat this check.
        require(self.api.head() == l.head and self.witness.api.head() == w.head,
                "WITNESS_HEAD_CHANGED")
        return l, w

    def read(self):
        return self.pair()[0]

    def replay_status(self, request_id, digest, **metadata):
        result = super().replay_status(request_id, digest, **metadata)
        if result == "UNKNOWN" and request_key(request_id) in self.witness._verified.aborted:
            return "ABORTED_REQUEST"
        return result

    def _new_claim_blocked(self, record):
        return request_key(record.request_id) in self.witness._verified.aborted

    def _append_record(self, snapshot, record):
        l, w = self.pair()
        require(l.head == snapshot.head, "WITNESS_HEAD_CHANGED")
        if record.state in ("started", "stale"):
            require(request_key(record.request_id) not in w.aborted, "WITNESS_ABORTED_REQUEST")
        # started: prepare/finalize + terminal prepare/abort + abandon pair.
        # A terminal attempt preserves the abort + abandon path. An abandon
        # itself can be interrupted repeatedly: finite capacity cannot promise
        # unbounded recovery. Stop closed and require owner migration.
        slots = 6 if record.state == "started" else 2 if record.state in ("stale", "abandoned") else 4
        self.witness.reserve(w, slots)
        # The base Ledger has already reserved L capacity for the terminal.
        tree = _sha(self.api.create_tree(l.tree, record.path, record.encode()))
        planned = _sha(self.api.create_commit(l.head, tree))
        p = WitnessRecord(len(w.ancestry), self.witness.generation, self.witness.ledger_id,
                self.anchor, l.head, planned, record.state,
                record.recovery_run_id or record.run_id, "prepare",
                request_key=request_key(record.request_id))
        prepared = self.witness.append(w, p)
        require(prepared.pending == p, "WITNESS_PREPARE_NOT_VERIFIED")
        current, observed = self.pair(allow_pending=True)
        require(current.head == l.head and observed.head == prepared.head,
                "WITNESS_HEAD_CHANGED")
        # The only path that advances L uses the commit just created by this
        # invocation; no persisted witness prepare may authorize this call.
        self.api.advance(planned)
        current, observed = self.pair(allow_pending=True)
        require(current.head == planned and observed.head == prepared.head,
                "WITNESS_APPEND_NOT_VERIFIED")
        self.witness.append(observed, replace(p, sequence=len(observed.ancestry), phase="finalize"))
        verified = self.read()
        require(verified.head == planned, "WITNESS_APPEND_NOT_VERIFIED")
        entries = verified.started if record.state == "started" else verified.terminal
        require(entries.get(record.request_id) == record, "WITNESS_APPEND_NOT_VERIFIED")

    def verify_claim(self, request_id, digest, run_id):
        """Re-read paired heads just before the worker enters Project code."""
        snapshot = self.read()
        record = snapshot.started.get(request_id)
        require(record is not None and record.digest == digest and record.run_id == run_id
                and request_id not in snapshot.terminal, "WITNESS_CLAIM_NOT_VERIFIED")

    def recover_pending(self, approval, *, ingress, run_id, main_sha, clock):
        """Owner-approved W-only recovery, never a Project or L mutation."""
        l, w = self.pair(allow_pending=True)
        p = w.pending
        require(p is not None and approval.epoch == self.witness.generation
                and (approval.witness_head, approval.ledger_head, approval.planned_commit,
                     approval.operation, approval.origin_run_id) ==
                    (w.head, l.head, p.planned, p.operation, p.origin_run_id)
                and run_id != p.origin_run_id
                and approval.not_before <= clock() < approval.expires_at,
                "WITNESS_RECOVERY_MISMATCH")
        # An untrusted W record cannot prove a run completed. Read fixed public
        # control-repo Actions metadata through the independent ingress token.
        require(ingress.completed_run_before(p.origin_run_id, approval.not_before),
                "WITNESS_ORIGIN_RUN_NOT_COMPLETED")
        expected_action = "abort" if l.head == p.previous else "finalize"
        require(approval.action == expected_action, "WITNESS_RECOVERY_MISMATCH")
        self.witness.reserve(w, 1)
        def check_recovery():
            current, observed = self.pair(allow_pending=True)
            ingress.check_main_head(main_sha)
            require(current.head == l.head and observed.head == w.head
                    and self.api.head() == l.head and self.witness.api.head() == w.head
                    and approval.not_before <= clock() < approval.expires_at,
                    "WITNESS_RECOVERY_MISMATCH")
        check_recovery()
        self.witness.append(w, replace(p, sequence=len(w.ancestry), phase=expected_action,
                                      recovery_run_id=run_id), before_advance=check_recovery)
        self.read()
        return True
