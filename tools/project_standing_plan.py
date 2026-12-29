"""P13 A1a: owner-local standing-policy *proposal* manager.

No GitHub write path, credential loader, Project or private-ledger reader.
The policy format is the existing P9 v1 format, not an authorization.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import time
import unicodedata
import urllib.error
import urllib.request

try:
    from .project_api import load_config
    from .project_request_worker import StandingPolicy, Rejected, MAX_ITEMS, MAX_POLICY_BYTES, timestamp, json_exact
    from .project_request_ingress import REQUEST_EVENTS
except ImportError:
    from project_api import load_config
    from project_request_worker import StandingPolicy, Rejected, MAX_ITEMS, MAX_POLICY_BYTES, timestamp, json_exact
    from project_request_ingress import REQUEST_EVENTS

UTC = timezone.utc
JST = timezone(timedelta(hours=9))
START_MARGIN = timedelta(minutes=5)
STATE_BYTES = 256 * 1024
MAX_RESPONSE = 4 * 1024 * 1024
MAX_GETS = MAX_ITEMS + 2
API_TIMEOUT = 10
API_BUDGET = 120
EVENT_LABELS = dict(zip(REQUEST_EVENTS, ("作業開始", "レビュー", "実機確認", "本人判断", "作業再開", "完了")))
PRESETS = (
    ("最小", ("working",)),
    ("作業管理", ("working", "review", "verification", "decision")),
    ("作業管理＋完了", ("working", "review", "verification", "decision", "complete")),
)
BOUNDARY_WARNING = (
    "変更時は既存開始時刻より前倒しせず、全対象共通の未来の開始境界。旧候補だけでなく新境界前に届く未確認要求も失効し得ます。"
    "手動適用前に本人が停止・drain・終端を確認するか、全体失効を明示判断してください。"
    "同秒や旧runのSecret snapshotはこのCLIでは保護できません。"
)
SCOPE_WARNING = (
    "ローカル設定案のみ。remote未確認・未変更。Project所属や現在値、処理済みは確認できません。"
    "既存認可、個別承認、P9/P11の保護は変わりません。"
)
EVENT_WARNING = (
    "resume: 未解決の本人対応解除には個別承認が必要。complete: Completed/Merged等の実状態・"
    "未解決本人対応保護が必要。イベント選択だけでは許可されません。setupは非対応。"
)


class PlanError(Exception):
    """Fixed local diagnostic, never echo raw input/API/OS errors."""


def need(condition, code="PLAN_INVALID"):
    if not condition:
        raise PlanError(code)


def clock():
    return datetime.now(UTC)


def stamp(value):
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def parse_time(value):
    try:
        return timestamp(value)
    except (Rejected, TypeError, ValueError, OverflowError):
        raise PlanError("TIME_INVALID") from None


def dual(value):
    return f"{stamp(value)} / {value.astimezone(JST).isoformat(timespec='seconds')} JST"


def boundary(now):
    # Ceiling, then a deliberate future margin; never reuse an old request time.
    return now.replace(microsecond=0) + START_MARGIN + timedelta(seconds=1)


def exact_json(raw):
    try:
        return json_exact(raw)
    except (Rejected, TypeError, ValueError, UnicodeError, RecursionError):
        raise PlanError("JSON_INVALID") from None


def compact(obj):
    return json.dumps(obj, ensure_ascii=True, separators=(",", ":"), allow_nan=False)


def policy_parse(raw):
    try:
        return StandingPolicy.parse(raw)
    except (Rejected, ValueError, TypeError, OverflowError, UnicodeError, RecursionError):
        raise PlanError("POLICY_INVALID") from None


def policy_dict(policy):
    return {
        "version": 1, "not_before": stamp(policy.not_before), "expires_at": stamp(policy.expires_at),
        "items": [
            {"repository": repo, "number": number, "kind": kind,
             "events": [e for e in REQUEST_EVENTS if e in events]}
            for (repo, number, kind), events in sorted(policy.items)
        ],
    }


def key_url(key):
    repo, number, kind = key
    return f"https://github.com/{repo}/{'issues' if kind == 'issue' else 'pull'}/{number}"


def key_valid(key):
    repo, number, kind = key
    return (repo in load_config().repositories and type(number) is int and
            0 < number <= 2**31-1 and kind in ("issue", "pr"))


def parse_url(raw):
    # Exact canonical link only. No host aliases, userinfo, port, escaped
    # path, query/fragment, or redirect resolution.
    match = re.fullmatch(r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/(issues|pull)/([1-9][0-9]{0,9})", raw)
    need(match is not None, "URL_INVALID")
    repo, path, number = match.groups()
    key = repo, int(number), "issue" if path == "issues" else "pr"
    need(key_valid(key), "URL_NOT_ALLOWED")
    return key


def events_valid(events):
    return (type(events) in (tuple, list) and bool(events)
            and all(type(e) is str and e in REQUEST_EVENTS for e in events)
            and len(set(events)) == len(events))


def safe_title(value):
    if not isinstance(value, str):
        return "（タイトル取得不能）"
    # C controls, bidi, format, surrogate, DEL/C1 and embedded lines cannot
    # inject terminal sequences or overwrite the trusted selection rows.
    cleaned = "".join("�" if unicodedata.category(ch).startswith("C") or
                      ch in "\u2028\u2029" else ch for ch in value[:120])
    return cleaned + ("…" if len(value) > 120 else "")


def ident_number(value):
    return type(value) is int and 0 < value <= 2**63-1


@dataclass(frozen=True)
class Observation:
    key: tuple
    identity: tuple | None
    title: str = ""
    state: str = "取得不能"
    revision: datetime | None = None
    code: str = "OK"

    @property
    def completed(self):
        return self.code == "OK" and self.state in ("Completed", "Merged")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class PublicMetadata:
    """Bounded anonymous HTTPS GET, fixed allowlist, no gh/env auth discovery.

    One repository GET per repository + one issue/PR GET per unique target.
    No retries; failed observations are unknown, never a cue to delete.
    """
    def __init__(self, *, opener=None, monotonic=time.monotonic):
        # Empty proxy mapping: no ambient proxies/netrc/auth discovery.
        self.opener = opener or urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        self.monotonic = monotonic
        self.calls = 0
        self.deadline = 0.0

    def get(self, path):
        need(any(path == f"/repos/{repo}" or re.fullmatch(
            re.escape(f"/repos/{repo}") + r"/(?:issues|pulls)/[1-9][0-9]{0,9}", path)
            for repo in load_config().repositories), "PUBLIC_PATH")
        need(self.calls < MAX_GETS, "PUBLIC_BUDGET")
        remaining = self.deadline - self.monotonic()
        need(remaining > 0, "PUBLIC_BUDGET")
        url = "https://api.github.com" + path
        req = urllib.request.Request(url, method="GET", headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "dev-workflow-standing-plan-read-only",
            "X-GitHub-Api-Version": "2022-11-28",
        })
        self.calls += 1
        try:
            with self.opener.open(req, timeout=min(API_TIMEOUT, remaining)) as response:
                need(response.status == 200 and response.geturl() == url, "PUBLIC_IDENTITY")
                raw = response.read(MAX_RESPONSE + 1)
                need(len(raw) <= MAX_RESPONSE, "PUBLIC_RESPONSE_LIMIT")
                need(self.monotonic() <= self.deadline, "PUBLIC_BUDGET")
                obj = exact_json(raw.decode("utf-8"))
                need(type(obj) is dict, "PUBLIC_RESPONSE")
                return obj
        except urllib.error.HTTPError as exc:
            code = exc.code
            limited = code == 429 or code == 403 and exc.headers is not None and (
                exc.headers.get("X-RateLimit-Remaining") == "0" or
                exc.headers.get("Retry-After") is not None)
            try:
                exc.close()
            except (OSError, HTTPException):
                # Retain the already observed HTTP classification even if
                # releasing the error response also encounters a disconnect.
                pass
            raise PlanError("PUBLIC_RATE_LIMIT" if limited else
                            "PUBLIC_REDIRECT" if 300 <= code < 400 else
                            "PUBLIC_UNAVAILABLE") from None
        except (OSError, HTTPException, ValueError, UnicodeError):
            # urllib may propagate http.client errors directly during open,
            # header processing, body reads or closing a response. No retry.
            raise PlanError("PUBLIC_UNAVAILABLE") from None

    def repository(self, repo):
        need(repo in load_config().repositories, "URL_NOT_ALLOWED")
        r = self.get(f"/repos/{repo}")
        need(r.get("full_name") == repo and r.get("html_url") == f"https://github.com/{repo}" and
             r.get("private") is False and r.get("visibility") == "public" and ident_number(r.get("id")),
             "PUBLIC_IDENTITY")
        return r["id"]

    def content(self, key, repo_id):
        repo, num, kind = key
        path = f"/repos/{repo}/{'issues' if kind == 'issue' else 'pulls'}/{num}"
        r = self.get(path)
        need(r.get("html_url") == key_url(key) and r.get("url") == "https://api.github.com"+path
             and type(r.get("number")) is int and r["number"] == num
             and ident_number(r.get("id")) and r.get("state") in ("open", "closed"), "PUBLIC_IDENTITY")
        repo_url = f"https://api.github.com/repos/{repo}"
        revision = parse_time(r.get("updated_at"))
        if kind == "issue":
            need("pull_request" not in r and r.get("repository_url") == repo_url, "PUBLIC_KIND")
            if r["state"] == "open":
                state = "Open"
            elif r.get("state_reason") == "completed":
                state = "Completed"
            elif r.get("state_reason") == "not_planned":
                state = "Closed / Not planned"
            else:
                state = "Closed / 理由未確認"
        else:
            base = r.get("base")
            base_repo = base.get("repo") if type(base) is dict else None
            need(type(base_repo) is dict and base_repo.get("full_name") == repo and
                 type(base_repo.get("id")) is int and base_repo["id"] == repo_id and
                 base_repo.get("private") is False and type(r.get("merged")) is bool and
                 "merged_at" in r, "PUBLIC_KIND")
            if r["merged"]:
                need(r["state"] == "closed", "PUBLIC_IDENTITY")
                parse_time(r.get("merged_at"))
                state = "Merged"
            else:
                need(r.get("merged_at") is None, "PUBLIC_IDENTITY")
                state = "Open" if r["state"] == "open" else "Closed / 未マージ"
        return Observation(key, (repo_id, r["id"]), safe_title(r.get("title")), state, revision)

    def observe(self, keys):
        keys = tuple(sorted(set(keys)))
        need(len(keys) <= MAX_ITEMS and all(key_valid(k) for k in keys), "TARGET_LIMIT")
        self.calls = 0
        self.deadline = self.monotonic() + API_BUDGET
        repos = {}
        blocked = None
        result = {}
        for key in keys:
            repo = key[0]
            try:
                if blocked:
                    raise PlanError(blocked)
                if repo not in repos:
                    try:
                        repos[repo] = self.repository(repo)
                    except PlanError as exc:
                        repos[repo] = str(exc)
                if isinstance(repos[repo], str):
                    raise PlanError(repos[repo])
                result[key] = self.content(key, repos[repo])
            except PlanError as exc:
                code = str(exc)
                if code in ("PUBLIC_RATE_LIMIT", "PUBLIC_BUDGET"):
                    blocked = code
                result[key] = Observation(key, None, code=code)
        return result


@dataclass(frozen=True)
class Proposal:
    policy: StandingPolicy
    identities: tuple = ()

    def items(self):
        return dict(self.policy.items)

    def ids(self):
        return dict(self.identities)

    def payload(self):
        return {"policy": policy_dict(self.policy), "identities": [
            {"repository": key[0], "number": key[1], "kind": key[2],
             "repo_id": ids[0], "content_id": ids[1]}
            for key, ids in sorted(self.identities)
        ]}


def local_policy(obj):  # empty is *only* a locally editable non-policy.
    need(type(obj) is dict and set(obj) == {"version", "not_before", "expires_at", "items"})
    need(type(obj["version"]) is int and obj["version"] == 1)
    if obj["items"] == []:
        start, end = parse_time(obj["not_before"]), parse_time(obj["expires_at"])
        try:
            need(start < end <= start + timedelta(days=30))
        except OverflowError:
            raise PlanError("TIME_INVALID") from None
        return StandingPolicy(start, end, ())
    return policy_parse(compact(obj))


def checked_proposal(raw):
    need(type(raw) is dict and set(raw) == {"policy", "identities"})
    policy = local_policy(raw["policy"])
    need(type(raw["identities"]) is list and len(raw["identities"]) <= MAX_ITEMS)
    ids, used = {}, set()
    items = dict(policy.items)
    for entry in raw["identities"]:
        need(type(entry) is dict and set(entry) == {"repository", "number", "kind", "repo_id", "content_id"})
        key = entry["repository"], entry["number"], entry["kind"]
        need(key_valid(key) and key in items and key not in ids)
        pair = entry["repo_id"], entry["content_id"]
        need(all(ident_number(i) for i in pair) and pair not in used)
        ids[key] = pair
        used.add(pair)
    # Existing worker rejects exact repo/num/kind duplicates. CLI additionally
    # rejects two incompatible kinds sharing the same GitHub repository number.
    need(len({k[:2] for k in items}) == len(items), "TARGET_KIND_CONFLICT")
    repo_ids = {}
    for key, pair in ids.items():
        need(repo_ids.setdefault(key[0], pair[0]) == pair[0], "PUBLIC_IDENTITY")
    return Proposal(policy, tuple(sorted(ids.items())))


def validate(proposal):
    return checked_proposal(proposal.payload())


def obs_code(proposal, obs, key):
    if obs is None:
        return "未取得"
    if obs.identity is None:
        return obs.code
    expected = proposal.ids().get(key)
    if expected is None:
        return "本人確認されたidentityなし"
    if obs.identity != expected:
        return "identity変更・要確認"
    return "OK"


@dataclass(frozen=True)
class Record:
    proposal: Proposal
    noted_at: datetime
    source: str

    def payload(self):
        return {"proposal": self.proposal.payload(), "noted_at": stamp(self.noted_at), "source": self.source}


def checked_record(raw):
    if raw is None:
        return None
    need(type(raw) is dict and set(raw) == {"proposal", "noted_at", "source"})
    need(raw["source"] in ("known_import", "owner_reported_applied"))
    proposal = checked_proposal(raw["proposal"])
    need(bool(proposal.policy.items))
    return Record(proposal, parse_time(raw["noted_at"]), raw["source"])


def identity_fences(proposals):
    keys, repos = {}, {}
    for proposal in proposals:
        if proposal is None:
            continue
        for key, ident in proposal.identities:
            need(keys.setdefault(key, ident) == ident and
                 repos.setdefault(key[0], ident[0]) == ident[0], "PUBLIC_IDENTITY")
    return keys, repos


def state_proposals(state):
    return (state.known.proposal if state.known else None,
            state.last_applied.proposal if state.last_applied else None,
            state.draft)


@dataclass(frozen=True)
class State:
    known: Record | None = None
    last_applied: Record | None = None
    draft: Proposal | None = None

    def payload(self):
        return {"version": 1, "known": self.known.payload() if self.known else None,
                "last_applied": self.last_applied.payload() if self.last_applied else None,
                "draft": self.draft.payload() if self.draft else None}

    @classmethod
    def parse(cls, raw):
        try:
            data = exact_json(raw)
            need(type(data) is dict and set(data) == {"version", "known", "last_applied", "draft"}
                 and type(data["version"]) is int and data["version"] == 1)
            known, applied = checked_record(data["known"]), checked_record(data["last_applied"])
            need(applied is None or applied.source == "owner_reported_applied")
            if known and known.source == "owner_reported_applied":
                need(known == applied)
            draft = checked_proposal(data["draft"]) if data["draft"] is not None else None
            state = cls(known, applied, draft)
            identity_fences(state_proposals(state))
            return state
        except (TypeError, ValueError, OverflowError, UnicodeError, RecursionError, PlanError):
            raise PlanError("STATE_CORRUPT") from None


class LocalStore:
    """Owner-only POSIX/WSL state, locked throughout interaction.

    Windows native file ACLs are deliberately unsupported; run through WSL.
    Same-owner/root modification is outside the security boundary.
    """
    def __init__(self, path):
        self.path = Path(path)
        self.fd = self.lock = None
        self.observed = None

    def __enter__(self):
        need(os.name == "posix", "WSL_REQUIRED")
        import fcntl
        need(self.path.is_absolute() and ".." not in self.path.parts, "STATE_PATH")
        flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
        fd = os.open("/", flags)
        try:
            # Traverse using dirfd + O_NOFOLLOW; reject shared writable
            # ancestors except root-owned sticky temporary directories.
            for index, part in enumerate(self.path.parts[1:]):
                last = index == len(self.path.parts)-2
                try:
                    child = os.open(part, flags, dir_fd=fd)
                except FileNotFoundError:
                    os.mkdir(part, 0o700, dir_fd=fd)
                    child = os.open(part, flags, dir_fd=fd)
                os.close(fd)
                fd = child
                info = os.fstat(fd)
                mode = stat.S_IMODE(info.st_mode)
                need(info.st_uid in (0, os.getuid()) and
                     (not mode & 0o022 or info.st_uid == 0 and mode & stat.S_ISVTX),
                     "STATE_PATH")
                if last:
                    need(info.st_uid == os.getuid() and mode == 0o700, "STATE_PERMISSIONS")
            need(self.path != Path("/"), "STATE_PATH")
            self.fd = fd
            fd = None
            self.lock = os.open("owner.lock", os.O_NOFOLLOW | os.O_CREAT | os.O_RDWR |
                                os.O_NONBLOCK, 0o600, dir_fd=self.fd)
            self.check_file(self.lock)
            try:
                fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise PlanError("STATE_LOCKED") from None
            return self
        except (OSError, PlanError):
            self.__exit__(None, None, None)
            if fd is not None:
                os.close(fd)
            raise PlanError("STATE_UNSAFE_OR_LOCKED") from None

    @staticmethod
    def check_file(fd):
        info = os.fstat(fd)
        need(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and
             stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1, "STATE_PERMISSIONS")

    def __exit__(self, *_):
        for name in ("lock", "fd"):
            fd = getattr(self, name)
            if fd is not None:
                os.close(fd)
                setattr(self, name, None)

    def check_lock(self):
        try:
            self.check_file(self.lock)
            expected = os.fstat(self.lock)
            actual = os.stat("owner.lock", dir_fd=self.fd, follow_symlinks=False)
            need(stat.S_ISREG(actual.st_mode) and
                 (actual.st_dev, actual.st_ino) == (expected.st_dev, expected.st_ino),
                 "STATE_SAVE_RECHECK")
        except OSError:
            raise PlanError("STATE_SAVE_RECHECK") from None

    def _read(self):
        self.check_lock()
        try:
            fd = os.open("state.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.fd)
        except FileNotFoundError:
            return State()
        except OSError:
            raise PlanError("STATE_UNSAFE") from None
        with os.fdopen(fd, "rb") as stream:
            self.check_file(stream.fileno())
            raw = stream.read(STATE_BYTES+1)
        need(len(raw) <= STATE_BYTES, "STATE_CORRUPT")
        try:
            return State.parse(raw.decode("utf-8"))
        except UnicodeError:
            raise PlanError("STATE_CORRUPT") from None

    def load(self):
        state = self._read()
        self.observed = state
        return state

    def save(self, state):
        raw = compact(state.payload()).encode("utf-8")
        need(len(raw) <= STATE_BYTES, "STATE_LIMIT")
        State.parse(raw.decode("utf-8"))
        # Refuse overwriting a file made unsafe/corrupt after this menu opened.
        need(self.observed is not None and self._read() == self.observed, "STATE_SAVE_RECHECK")
        temp = ".state-" + secrets.token_hex(16)
        created = False
        try:
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=self.fd)
            created = True
            with os.fdopen(fd, "wb") as stream:
                self.check_file(stream.fileno())
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, "state.json", src_dir_fd=self.fd, dst_dir_fd=self.fd)
            created = False
            os.fsync(self.fd)
            self.observed = state
        except OSError:
            # Replacement might have completed before fsync error. Caller may
            # not continue saving on an uncertain state; reopen/review.
            raise PlanError("STATE_SAVE_RECHECK") from None
        finally:
            if created:
                try:
                    os.unlink(temp, dir_fd=self.fd)
                except OSError:
                    pass


class Planner:
    def __init__(self, state, api, *, now=clock):
        self.state, self.api, self.now = state, api, now
        self.proposal = state.draft or (state.known.proposal if state.known else None)
        self.observations = {}
        self.history, self.repo_history = identity_fences(state_proposals(state))

    def remember(self, proposal):
        keys = dict(self.history)
        repos = dict(self.repo_history)
        for key, ident in proposal.identities:
            need(keys.setdefault(key, ident) == ident and
                 repos.setdefault(key[0], ident[0]) == ident[0], "PUBLIC_IDENTITY")
        self.history, self.repo_history = keys, repos

    def require_draft(self):
        need(self.proposal is not None, "NEW_OR_IMPORT")
        return self.proposal

    def new(self, expiry):
        need(self.state.known is None and self.proposal is None, "IMPORT_OR_DISCARD_FIRST")
        self.proposal = validate(Proposal(StandingPolicy(boundary(self.now()), expiry, ())))

    def import_policy(self, raw, owner_applied=False):
        policy = policy_parse(raw)
        base = validate(Proposal(policy))
        observations = self.api.observe(base.items())
        # Initial import records presently observed IDs, not historical IDs.
        # Never silently replace IDs previously recorded for the same target.
        ids = {}
        for key, obs in observations.items():
            if key in self.history:
                ids[key] = self.history[key]
            elif obs.identity is not None and self.repo_history.get(key[0], obs.identity[0]) == obs.identity[0]:
                ids[key] = obs.identity
        plan = validate(Proposal(policy, tuple(sorted(ids.items()))))
        self.remember(plan)
        rec = Record(plan, self.now(), "owner_reported_applied" if owner_applied else "known_import")
        self.state = replace(self.state, known=rec, last_applied=rec if owner_applied else self.state.last_applied, draft=None)
        self.proposal, self.observations = plan, observations

    def refresh(self):
        plan = self.require_draft()
        self.observations = self.api.observe(plan.items())
        return self.observations

    def known_start(self):
        return self.state.known.proposal.policy.not_before if self.state.known else None

    def edit_window(self, items, expiry=None):
        old = self.require_draft()
        until = old.policy.expires_at if expiry is None else expiry
        # An edit can delay admission (including after restarting), but never
        # advance the current start. The known baseline also fences an early
        # draft produced by the old implementation; it remains readable so
        # the owner can rebase or discard it rather than losing local data.
        floor = max(old.policy.not_before, self.known_start() or old.policy.not_before)
        start = max(floor, boundary(self.now()))
        if not items and expiry is None and until <= start:
            # Only the empty local proposal may retain an expired window.
            # It still is not a valid worker policy and cannot be renewed
            # implicitly by a subsequent add.
            start = floor
        need(timedelta(0) < until - start <= timedelta(days=30), "WINDOW_INVALID")
        return start, until

    def change(self, items, ids, expiry=None, *, rebase=False):
        old = self.require_draft()
        until = old.policy.expires_at if expiry is None else expiry
        if items == old.items() and until == old.policy.expires_at and not rebase:
            return False
        start, until = self.edit_window(items, expiry)
        # Keep the existing end unless the owner explicitly edits it.
        plan = validate(Proposal(StandingPolicy(start, until, tuple(sorted(items.items()))),
                                 tuple(sorted(ids.items()))))
        self.remember(plan)
        self.proposal = plan
        return True

    def add(self, keys, events):
        old = self.require_draft()
        need(events_valid(events), "EVENT_INVALID")
        keys = tuple(keys)
        need(all(key_valid(k) for k in keys) and len(keys) <= MAX_ITEMS, "TARGET_LIMIT")
        items, ids = old.items(), old.ids()
        existing = set(items)
        fresh = sorted(set(keys) - existing)
        need(len(items) + len(fresh) <= MAX_ITEMS, "TARGET_LIMIT")
        need(len({k[:2] for k in existing.union(fresh)}) == len(existing.union(fresh)), "TARGET_KIND_CONFLICT")
        if not fresh:
            return 0, len(keys)
        # Reject invalid new windows and capacity before doing even GET.
        preview = dict(items)
        preview.update({k: frozenset(events) for k in fresh})
        start, until = self.edit_window(preview)
        validate(Proposal(StandingPolicy(start, until, tuple(sorted(preview.items()))),
                          tuple(sorted(ids.items()))))
        observations = self.api.observe(fresh)
        need(all(obs.identity is not None for obs in observations.values()), "PUBLIC_TARGET_RECHECK")
        for key in fresh:
            obs = observations[key]
            # Removed-and-readded known target is not automatically rebound
            # to replacement content. Require explicit removal of historical
            # record / separate review rather than silently migrating scope.
            need(self.history.get(key, obs.identity) == obs.identity and
                 self.repo_history.get(key[0], obs.identity[0]) == obs.identity[0],
                 "PUBLIC_IDENTITY")
            for rec in (self.state.known, self.state.last_applied):
                if rec and key in rec.proposal.items():
                    need(rec.proposal.ids().get(key) == obs.identity, "PUBLIC_IDENTITY")
            items[key] = frozenset(events)
            ids[key] = obs.identity
        self.change(items, ids)
        self.observations.update(observations)
        return len(fresh), len(keys)-len(fresh)

    def remove(self, keys):
        old = self.require_draft()
        items, ids = old.items(), old.ids()
        need(bool(keys) and set(keys) <= set(items), "SELECTION_INVALID")
        for key in keys:
            items.pop(key)
            ids.pop(key, None)
        self.change(items, ids)
        self.observations = {k: v for k, v in self.observations.items() if k in items}

    def select_events(self, keys, events):
        old = self.require_draft()
        items = old.items()
        need(events_valid(events) and bool(keys) and set(keys) <= set(items), "SELECTION_INVALID")
        for key in keys:
            items[key] = frozenset(events)
        return self.change(items, old.ids())

    def expiry(self, expires_at):
        old = self.require_draft()
        return self.change(old.items(), old.ids(), expires_at, rebase=True)

    def discard(self, saved):
        self.state = saved
        self.proposal = saved.draft or (saved.known.proposal if saved.known else None)
        self.observations = {}

    def staged(self):
        if self.state.draft is None and self.state.known and self.proposal == self.state.known.proposal:
            return self.state
        return replace(self.state, draft=self.proposal)

    def changed(self):
        base = self.state.known.proposal if self.state.known else None
        return self.proposal != base

    def validate_saving(self):
        proposal = self.require_draft()
        validate(proposal)
        if self.changed() and proposal.items():
            known_start = self.known_start()
            need(known_start is None or proposal.policy.not_before >= known_start,
                 "BOUNDARY_BEFORE_KNOWN")
            need(proposal.policy.not_before > self.now(), "BOUNDARY_EXPIRED")
            # Fixed fresh GET snapshot for save; no inference of current
            # authorization, Project state or remote Secret contents.
            self.refresh()
            need(all(obs_code(proposal, self.observations.get(k), k) == "OK" for k in proposal.items()),
                 "PUBLIC_TARGET_RECHECK")
            need(proposal.policy.not_before > self.now(), "BOUNDARY_EXPIRED")


def warning(policy, now):
    if now >= policy.expires_at:
        return "期限切れ（自動延長なし）"
    remaining = policy.expires_at - now
    days = remaining.total_seconds()/86400
    tag = "期限1日以内" if days <= 1 else "期限3日以内" if days <= 3 else "期限7日以内" if days <= 7 else "期限余裕あり"
    if policy.not_before > now:
        return "開始待ち / " + tag
    return tag


def labeled(events):
    return ", ".join(f"{e}（{EVENT_LABELS[e]}）" for e in REQUEST_EVENTS if e in events) or "なし"


def diff_lines(base, plan):
    if plan is None:
        return ["設定案なし"]
    old = base.items() if base else {}
    new = plan.items()
    lines = [f"対象件数 {len(old)} → {len(new)}",
             f"開始: {dual(base.policy.not_before) if base else 'なし'} → {dual(plan.policy.not_before)}",
             f"期限: {dual(base.policy.expires_at) if base else 'なし'} → {dual(plan.policy.expires_at)}"]
    if base is not None and plan.policy.not_before < base.policy.not_before:
        lines.append("開始時刻の前倒し案（保存不可）。期限変更で再設定するか、案を破棄してください。")
    extended = base is not None and plan.policy.expires_at > base.policy.expires_at
    if extended:
        lines.append("全対象の期限延長案（引き継ぐ既存対象も変更）")
    for k in sorted(set(old) | set(new)):
        if old.get(k) != new.get(k):
            change = "追加" if k not in old else "削除" if k not in new else "イベント変更"
            lines.append(f"{change} {key_url(k)}: {labeled(old.get(k, ()))} → "
                         f"{labeled(new.get(k, ()))}")
        elif extended:
            lines.append(f"期限延長（イベント維持） {key_url(k)}")
    if base == plan:
        lines.append("変更なし")
    if not new:
        lines.append("0件は現行Secret schemaでは無効。ローカル空案のみ。停止・削除を実行しません。")
    return lines


ERRORS = {
    "NEW_OR_IMPORT": "先に新規案作成または明示importを行ってください。",
    "IMPORT_OR_DISCARD_FIRST": "既存案が存在します。新規初期化では上書きしません。",
    "STATE_CORRUPT": "保存ファイル破損。元ファイルを保全して本人が復旧してください。自動初期化しません。",
    "STATE_UNSAFE_OR_LOCKED": "保存先/権限/排他が不正、または別ウィンドウが使用中です。停止します。",
    "STATE_SAVE_RECHECK": "保存結果未確定。再起動して確かめてください。連続保存しません。",
    "WSL_REQUIRED": "Windows nativeは非対応です。本人専用WSL/Linux上で起動してください。",
    "PUBLIC_TARGET_RECHECK": "公開対象の取得またはidentity照合が不完全です。自動削除・変更確定はしません。",
    "BOUNDARY_EXPIRED": "開始境界が過ぎています。期限と未来境界を明示的に見直してください。",
    "BOUNDARY_BEFORE_KNOWN": "既知policyより開始時刻が前倒しされています。期限変更で再設定するか案を破棄してください。",
    "WINDOW_INVALID": "開始境界より後、かつ開始から最大30日以内の期限が必要です。期限を明示的に見直してください。",
    "PUBLIC_UNAVAILABLE": "通信が完了しませんでした。未確認として扱い、ローカル案は保持します。",
    "POLICY_INVALID": "現行v1条件に不適合（1〜100件・16KiB・最大30日・共通期限・許可イベント）。入力/設定案を確認してください。",
}


class Menu:
    def __init__(self, store, api, *, read=input, write=print, now=clock):
        self.store, self.read, self.write = store, read, write
        self.saved = store.load()
        self.planner = Planner(self.saved, api, now=now)

    def say(self, message):
        self.write(message)

    def ask(self, prompt):
        value = self.read(prompt)
        need(len(value) <= MAX_POLICY_BYTES, "INPUT_LIMIT")
        return value

    def multiline(self, prompt, limit, byte_limit):
        self.say(prompt + "：空行で確定、CANCELで取消")
        lines = []
        while True:
            line = self.ask("> ")
            if line == "CANCEL":
                return None
            if not line:
                return "\n".join(lines)
            lines.append(line)
            need(len(lines) <= limit and len("\n".join(lines).encode("utf-8")) <= byte_limit, "INPUT_LIMIT")

    def status(self):
        p = self.planner
        self.say(SCOPE_WARNING)
        if p.state.known:
            source = "本人保全コピー" if p.state.known.source == "known_import" else "本人適用申告"
            self.say(f"既知policy（{source}、本人入力 {dual(p.state.known.noted_at)}）/"
                     f"開始 {dual(p.state.known.proposal.policy.not_before)} / "
                     f"期限 {dual(p.state.known.proposal.policy.expires_at)} / "
                     f"{warning(p.state.known.proposal.policy, p.now())}")
        else:
            self.say("既知policyなし（remoteの有無は不明）")
        if p.state.last_applied:
            self.say(f"最後の適用記録（本人申告のみ） {dual(p.state.last_applied.noted_at)} / "
                     f"{len(p.state.last_applied.proposal.items())}件 / 期限 {dual(p.state.last_applied.proposal.policy.expires_at)}")
        else:
            self.say("本人適用記録なし")
        if p.proposal:
            self.say(f"ローカル案 {len(p.proposal.items())}件 / "
                     f"{warning(p.proposal.policy, p.now())} / 期限 {dual(p.proposal.policy.expires_at)}")
            self.say("未保存変更あり" if p.staged() != self.saved else "現在のローカル案")
            if p.known_start() is not None and p.proposal.policy.not_before < p.known_start():
                self.say(f"BOUNDARY_BEFORE_KNOWN: {ERRORS['BOUNDARY_BEFORE_KNOWN']}")
        else:
            self.say("ローカル案なし。新規案作成か既知policy importを選択してください。")

    def list(self, *, refresh=False, cleanup=False):
        p = self.planner
        plan = p.require_draft()
        if refresh:
            p.refresh()
        keys = sorted(plan.items())
        if cleanup:
            # Unknown observations are displayed, but cannot be selected
            # from the cleanup screen. Regular explicit removal remains.
            for key in keys:
                check = obs_code(plan, p.observations.get(key), key)
                if check != "OK":
                    self.say(f"確認不能（整理候補にしない） {key_url(key)}: {check}")
            keys = [k for k in keys if obs_code(plan, p.observations.get(k), k) == "OK"
                    and p.observations[k].completed]
        last_repo = None
        for index, key in enumerate(keys, 1):
            if key[0] != last_repo:
                self.say(f"[{key[0]}]")
                last_repo = key[0]
            obs = p.observations.get(key)
            check = obs_code(plan, obs, key)
            # No raw API title/status unless identity matches.
            details = f"{obs.state} / {obs.title} / 更新 {stamp(obs.revision)}" if check == "OK" else check
            candidate = " / 整理候補（Project Doneの証拠ではない）" if check == "OK" and obs.completed else ""
            self.say(f"{index}. {key_url(key)} [{labeled(plan.items()[key])}]"
                         f" {details}{candidate}")
        if cleanup:
            self.say("整理候補だけを表示しました。自動削除はしません。明示選択した対象のみローカル案から削除できます。")
        return keys

    def choose_keys(self, keys):
        raw = self.ask("対象番号（空白区切り、複数可、空欄取消）: ")
        if not raw:
            return None
        numbers = raw.split()
        need(all(re.fullmatch(r"[1-9][0-9]{0,2}", n) and int(n) <= len(keys) for n in numbers), "SELECTION_INVALID")
        return [keys[i-1] for i in sorted({int(n) for n in numbers})]

    def choose_events(self):
        self.say(EVENT_WARNING)
        for i, (label, ev) in enumerate(PRESETS, 1):
            self.say(f"{i}. {label}: {', '.join(ev)}")
        self.say("4. カスタム（working review verification decision resume complete）")
        raw = self.ask("プリセット（最小=1を明示選択、空欄取消）: ")
        if not raw:
            return None
        if raw in ("1", "2", "3"):
            return PRESETS[int(raw)-1][1]
        need(raw == "4", "EVENT_INVALID")
        events = self.ask("許可イベント（空白区切り、空欄取消）: ").split()
        if not events:
            return None
        need(events_valid(events), "EVENT_INVALID")
        return tuple(events)

    def diff(self):
        p = self.planner
        base = p.state.known.proposal if p.state.known else None
        for line in diff_lines(base, p.proposal):
            self.say(line)
        self.say(BOUNDARY_WARNING)
        self.say(SCOPE_WARNING)

    def save(self):
        self.diff()
        p = self.planner
        if p.staged() == self.saved:
            self.say("変更なし。保存操作不要。")
            return
        proposal = p.require_draft()
        if p.state.known and proposal.policy.expires_at > p.state.known.proposal.policy.expires_at:
            if self.ask("既存全対象を含む期限延長案です。確認 EXTEND: ") != "EXTEND":
                return
        if self.ask("ローカル保存のみ。確認 SAVE（その他は取消）: ") != "SAVE":
            return
        try:
            p.validate_saving()
        except PlanError as exc:
            if str(exc) != "PUBLIC_TARGET_RECHECK":
                raise
            # A1a permits preservation of a local *unverified* proposal,
            # not authorizing or exporting it. Anonymous REST limit can
            # prevent a 100-target fresh observation. Preserve drafts only
            # with explicit acknowledgement, never mark them confirmed.
            self.say("公開確認不完全。適用可能性は未確認です。期限延長・identity変更等も確定／適用しません。")
            for key in sorted(proposal.items()):
                code = obs_code(proposal, p.observations.get(key), key)
                if code != "OK":
                    self.say(f"{key_url(key)}: {code}")
            if self.ask("未確認のローカル案としてのみ保存 SAVE_UNVERIFIED: ") != "SAVE_UNVERIFIED":
                return
            need(proposal.policy.not_before > p.now(), "BOUNDARY_EXPIRED")
        self.store.save(p.staged())
        self.saved = p.staged()
        self.say("ローカル案を保存しました。remote未確認・未変更。Secret反映ではありません。")

    def run(self):
        self.status()
        while True:
            try:
                self.say("\nGitHub Projects 自動更新管理 (A1a・ローカル案のみ)\n"
                         "1. 対象一覧（公開再確認）  2. 対象一括追加  3. 対象一括削除\n"
                         "4. 許可イベント変更  5. 有効期限変更案  6. 完了済み整理候補\n"
                         "7. 差分確認  8. 設定案保存  9. 既知policy明示import\n"
                         "10. 新規空案  11. 未保存変更破棄  12. ローカル案破棄\n"
                         "13. 本人適用記録表示  0. 終了")
                action = self.ask("選択: ")
                p = self.planner
                if action == "0":
                    if p.staged() != self.saved and self.ask("未保存の変更があります。破棄して終了 DISCARD: ") != "DISCARD":
                        continue
                    return 0
                if action == "1":
                    self.status()
                    self.list(refresh=True)
                elif action == "2":
                    p.require_draft()
                    raw = self.multiline("Issue/PR URLを一括貼付", MAX_ITEMS, MAX_POLICY_BYTES)
                    if raw:
                        keys = [parse_url(line) for line in raw.splitlines()]
                        events = self.choose_events()
                        if events:
                            added, dup = p.add(keys, events)
                            self.say(f"追加 {added}件、重複維持 {dup}件（既存イベントを変更しません）")
                elif action in ("3", "4", "6"):
                    keys = self.list(refresh=action == "6", cleanup=action == "6")
                    selected = self.choose_keys(keys)
                    if selected:
                        if action == "4":
                            events = self.choose_events()
                            if events:
                                p.select_events(selected, events)
                        else:
                            self.say("削除候補: " + " ".join(key_url(k) for k in selected))
                            if self.ask("ローカル案から削除 REMOVE: ") == "REMOVE":
                                p.remove(selected)
                elif action in ("5", "10"):
                    raw = self.ask("共通期限 UTC (YYYY-MM-DDTHH:MM:SSZ、空欄取消): ")
                    if raw:
                        expiry = parse_time(raw)
                        if action == "5":
                            p.expiry(expiry)
                        else:
                            p.new(expiry)
                        self.say(BOUNDARY_WARNING)
                elif action == "7":
                    self.diff()
                elif action == "8":
                    self.save()
                elif action == "9":
                    raw = self.multiline("本人保全済みの既知v1 policy（remote読戻し不可）を貼付", 1000, MAX_POLICY_BYTES)
                    if not raw:
                        continue
                    policy = policy_parse(raw)
                    for line in diff_lines(p.state.known.proposal if p.state.known else None, Proposal(policy)):
                        self.say(line)
                    self.say("既存ローカル編集を置換する案です。公開identityは現在の観測のみ。"
                             "本人申告の適用記録なら APPLIED、既知コピーなら IMPORT。")
                    choice = self.ask("確認（IMPORT / APPLIED / 取消）: ")
                    if choice in ("IMPORT", "APPLIED"):
                        p.import_policy(raw, owner_applied=choice == "APPLIED")
                        self.say("読込済み（未保存）。remote実値の確認ではありません。")
                elif action == "11":
                    if self.ask("未保存変更のみ破棄 DISCARD: ") == "DISCARD":
                        p.discard(self.saved)
                elif action == "12":
                    if self.ask("保存済みローカル案を破棄（既知・本人申告記録は保持） DISCARD: ") == "DISCARD":
                        # Explicit durable discard, no remote effect.
                        next_state = replace(self.saved, draft=None)
                        self.store.save(next_state)
                        self.saved = next_state
                        p.discard(next_state)
                elif action == "13":
                    rec = p.state.last_applied
                    if rec is None:
                        self.say("本人適用記録なし")
                    else:
                        self.say(f"本人申告のみ {dual(rec.noted_at)}（remote実値ではありません）")
                        for line in diff_lines(None, rec.proposal):
                            self.say(line)
                else:
                    self.say("選択肢を確認してください。")
            except PlanError as exc:
                self.say(f"停止: {exc} / {ERRORS.get(str(exc), '入力または確認条件を見直してください。')}")
                if str(exc).startswith("STATE_"):
                    return 1
            except (EOFError, KeyboardInterrupt, UnicodeError):
                self.say("中断：未保存変更は反映しません。remote未変更。")
                return 1


def main(argv=None):
    ap = argparse.ArgumentParser(description="P13 A1a standing policy ローカル設定案（書込みAPIなし）")
    ap.add_argument("command", nargs="?", choices=("menu", "status"), default="menu")
    ap.add_argument("--hold-on-exit", action="store_true")
    # Fixed dedicated owner-only storage. Never use P12/P10 path, current
    # working tree, XDG overrides or credential directories.
    args = ap.parse_args(argv)
    try:
        with LocalStore(Path.home()/".local/state/dev-workflow-p13-plan") as store:
            menu = Menu(store, PublicMetadata())
            if args.command == "status":
                menu.status()
                code = 0
            else:
                code = menu.run()
    except (PlanError, OSError) as exc:
        diagnostic = str(exc) if isinstance(exc, PlanError) else "STATE_IO"
        print(f"停止: {diagnostic} / {ERRORS.get(diagnostic, '保存先とWSL環境を確認してください。')}")
        code = 1
    if args.hold_on_exit and sys.stdin.isatty():
        try:
            input("Enterで閉じる: ")
        except (EOFError, KeyboardInterrupt):
            pass
    return code


if __name__ == "__main__":
    raise SystemExit(main())
