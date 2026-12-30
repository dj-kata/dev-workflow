"""P13 A1b-1: read-only, owner-local observation, never application readiness.

No credential discovery/configuration, write endpoint, or private destination.
The credential provider is an explicit injection point; production has none.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from http.client import HTTPException
import os
from pathlib import Path
import re
import stat
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener, ProxyHandler, HTTPRedirectHandler

try:
    from .project_request_worker import json_exact, timestamp, Rejected
except ImportError:
    from project_request_worker import json_exact, timestamp, Rejected

API = "https://api.github.com"
ROOT = "/repos/dj-kata/dev-workflow"
ENV = ROOT + "/environments/project-requests"
MAIN = ROOT + "/git/ref/heads/main"
WORKFLOW = ROOT + "/actions/workflows/project-requests.yml"
REPO_ID = 1513457188
OWNER_ID = 61326119
WORKFLOW_ID = 470595085
FIXED = frozenset(("/user", ROOT, MAIN, WORKFLOW, ENV))
LISTS = {ROOT + "/actions/variables": ("variables", 30),
         ENV + "/variables": ("variables", 30),
         ENV + "/secrets": ("secrets", 100)}
LIMIT = 32
MINIMUM_GETS = 9  # five fixed identities + 3 list heads + last main observation
MAX_PAGES = 5
MAX_BODY = 4 * 1024 * 1024
TIMEOUT = 10
TIME_BUDGET = 120
# Fixed names only, no arbitrary values in output. Shadow of any P9-used
# variable is conservatively rejected (same names as the current P12 context).
VARIABLES = frozenset((
    "PROJECT_AUTOMATION_ENABLED", "PROJECT_REQUESTS_ENABLED",
    "PROJECT_REQUESTS_ENV_READY", "PROJECT_REQUESTS_APPROVAL_READY",
    "PROJECT_AUTOMATION_APPLY_ENABLED", "PROJECT_REQUESTS_APPLY_ENABLED",
    "PROJECT_REQUESTS_NOT_BEFORE", "PROJECT_REQUESTS_APPLY_NOT_BEFORE",
    "PROJECT_REQUEST_ISSUE_NUMBER", "PROJECT_REQUEST_ISSUE_ID",
    "PROJECT_REQUEST_LEDGER_MODE", "PROJECT_REQUEST_LEDGER_PROTECTED",
    "PROJECT_REQUEST_LEDGER_ISOLATED", "PROJECT_REQUEST_LEDGER_FREE_RISK_ACCEPTED",
    "PROJECT_REQUESTS_SCHEDULE_ENABLED", "PROJECT_REQUESTS_STANDING_ENABLED",
))
READY_FLAGS = ("PROJECT_AUTOMATION_ENABLED", "PROJECT_REQUESTS_ENABLED",
               "PROJECT_REQUESTS_ENV_READY", "PROJECT_REQUESTS_APPROVAL_READY",
               "PROJECT_REQUEST_LEDGER_ISOLATED")
STANDING = "PROJECT_REQUESTS_STANDING_ENABLED"
POLICY = "PROJECT_REQUEST_STANDING_POLICY"
INDIVIDUAL = "PROJECT_REQUEST_INDIVIDUAL_APPROVALS"
RECOVERY = "PROJECT_REQUEST_WITNESS_RECOVERY"
# A1b-2 must integrate a persistent guard in P12 before introducing writes.
# No journal is created by A1b-1; presence of any future marker stops inspection.
FUTURE_JOURNAL = "a1b-transaction.json"


class RemoteStop(Exception):
    """Fixed diagnostic, never interpolating transport, credential or payload."""


def check(ok, code="REMOTE_UNVERIFIED"):
    if not ok:
        raise RemoteStop(code)


def positive(value):
    return type(value) is int and 0 < value <= 2**63 - 1


def utc(value):
    try:
        return timestamp(value)
    except (Rejected, ValueError, OverflowError, TypeError):
        raise RemoteStop("REMOTE_SCHEMA") from None


def parse_json(raw):
    try:
        return json_exact(raw.decode("utf-8"))
    except (Rejected, UnicodeError, TypeError, ValueError, RecursionError):
        raise RemoteStop("REMOTE_SCHEMA") from None


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def allowed_path(path):
    return path in FIXED or any(
        re.fullmatch(re.escape(endpoint) + rf"\?per_page={size}&page=[1-{MAX_PAGES}]", path)
        for endpoint, (_, size) in LISTS.items())


def dedicated_credential():
    # Intentionally not configurable until owner approval of credential setup.
    # No env, shell/gh, files, keyring, DPAPI, netrc or ambient fallback.
    return None


class ReadOnlyAdapter:
    """Inject only an explicit dedicated credential provider and P19 budget.

    Provider must supply a dedicated ephemeral token, never other credentials.
    There is no production loader/registration/credential prompt in A1b-1.
    A fake opener supports all acceptance tests without actual network access.
    """
    def __init__(self, *, credential=dedicated_credential, budget, opener=None,
                 monotonic=time.monotonic):
        self.credential = credential
        self.budget = budget
        self.opener = opener
        self.monotonic = monotonic
        self.calls = 0
        self.bytes_read = 0
        self.deadline = 0
        self._minimum_left = 0

    @contextmanager
    def session(self):
        self.calls = self.bytes_read = 0
        self.deadline = self.monotonic() + TIME_BUDGET
        self._minimum_left = MINIMUM_GETS
        try:
            token = self.credential()
        except Exception:
            raise RemoteStop("REMOTE_CREDENTIAL_UNAVAILABLE") from None
        check(token is not None, "REMOTE_AUTH_NOT_CONFIGURED")
        # The transport accepts only the dedicated fine-grained token format;
        # this cannot prove server-side scope. No token in argv/env/log/state.
        check(type(token) is str and re.fullmatch(r"github_pat_[A-Za-z0-9_]{20,240}", token),
              "REMOTE_CREDENTIAL_INVALID")
        opener = self.opener if self.opener is not None else build_opener(
            ProxyHandler({}), NoRedirect())
        try:
            yield lambda path: self._get(path, token, opener)
        finally:
            # Python strings cannot be securely zeroized; don't retain a token
            # field or cache authenticated payloads.
            token = None

    def _get(self, path, token, opener):
        check(type(path) is str and allowed_path(path), "REMOTE_PATH")
        check(self.calls < LIMIT and self.monotonic() < self.deadline,
              "REMOTE_BUDGET")
        # A server fence or a known insufficient observation stops before GET.
        # No extra rate_limit GET; no retry or fallback.
        check(self.budget.estimate(max(1, self._minimum_left)) not in ("blocked", "short"),
              "REMOTE_QUOTA_RECHECK")
        url = API + path
        req = Request(url, method="GET", headers={
            "Authorization": "Bearer " + token,
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "dev-workflow-standing-owner-read-only",
        })
        seen = False
        self.calls += 1
        self._minimum_left = max(0, self._minimum_left - 1)
        try:
            with opener.open(req, timeout=min(TIMEOUT, self.deadline-self.monotonic())) as response:
                self.budget.observe(response.headers, response.status)
                seen = True
                check(response.geturl() == url and response.status == 200,
                      "REMOTE_RESPONSE_UNVERIFIED")
                raw = response.read(MAX_BODY + 1)
                self.bytes_read += len(raw)
                declared = response.headers.get("Content-Length")
                check(len(raw) <= MAX_BODY and (declared is None or
                      (type(declared) is str and declared.isdecimal() and len(declared) < 12
                       and len(raw) == int(declared))), "REMOTE_RESPONSE_UNVERIFIED")
                check(self.monotonic() <= self.deadline, "REMOTE_BUDGET")
                data = parse_json(raw)
                check(type(data) is dict, "REMOTE_SCHEMA")
                # Keep the minimum required remainder honest when a list
                # announces more pages; no speculative request for capacity.
                for endpoint, (_, size) in LISTS.items():
                    if path == f"{endpoint}?per_page={size}&page=1":
                        total = data.get("total_count")
                        if type(total) is int and 0 <= total <= size * MAX_PAGES:
                            self._minimum_left += max(0, (total + size-1)//size - 1)
                return data
        except HTTPError as exc:
            self.budget.observe(exc.headers, exc.code)
            seen = True
            try:
                exc.close()
            except (OSError, HTTPException):
                pass
            code = ("REMOTE_QUOTA_RECHECK" if exc.code == 429 or
                    (exc.code == 403 and self.budget.blocked()) else
                    "REMOTE_ACCESS_UNVERIFIED" if exc.code in (401, 403, 404, 410) else
                    "REMOTE_RESPONSE_UNVERIFIED")
            raise RemoteStop(code) from None
        except (URLError, OSError, HTTPException, ValueError, UnicodeError, TypeError, AttributeError):
            raise RemoteStop("REMOTE_CONNECTION_UNVERIFIED") from None
        finally:
            if not seen:
                self.budget.observe(None)


def exact_names(read, endpoint):
    key, size = LISTS[endpoint]
    found = {}
    seen = set()
    total = None
    for page in range(1, MAX_PAGES+1):
        raw = read(f"{endpoint}?per_page={size}&page={page}")
        count, values = raw.get("total_count"), raw.get(key)
        check(type(count) is int and 0 <= count <= size * MAX_PAGES
              and type(values) is list and len(values) <= size,
              "REMOTE_PAGINATION_UNVERIFIED")
        if total is None:
            total = count
        check(total == count and len(values) == min(size, total-len(seen)),
              "REMOTE_PAGINATION_UNVERIFIED")
        for row in values:
            check(type(row) is dict and type(row.get("name")) is str and
                  re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,254}", row["name"]),
                  "REMOTE_SCHEMA")
            name = row["name"].upper()
            check(name not in seen, "REMOTE_PAGINATION_UNVERIFIED")
            seen.add(name)
            # Preserve only allowed named metadata/values. Other names count
            # for pagination but are not exposed in return value or output.
            if name in (VARIABLES if key == "variables" else (POLICY, INDIVIDUAL, RECOVERY)):
                found[name] = row
        if len(seen) == total:
            return found
    raise RemoteStop("REMOTE_PAGINATION_UNVERIFIED")


def main_ref(value):
    obj = value.get("object")
    check(value.get("ref") == "refs/heads/main" and
          value.get("url") == API + ROOT + "/git/refs/heads/main" and
          type(obj) is dict and obj.get("type") == "commit" and
          type(obj.get("sha")) is str and re.fullmatch("[0-9a-f]{40}", obj["sha"]),
          "REMOTE_IDENTITY")
    return obj["sha"]


def valid_metadata(row):
    if row is None:
        return False
    check(utc(row.get("created_at")) <= utc(row.get("updated_at")), "REMOTE_SCHEMA")
    return True


@dataclass(frozen=True)
class Snapshot:
    standing: str
    policy_present: bool
    individual_ready_flags: bool
    individual_metadata: bool
    recovery_metadata: bool
    workflow: str
    main_sha: str
    # Only for comparing snapshots internally, never to authorize an update.
    # Observed state is not an atomic lock, or proof of worker receipt.
    observed_at: datetime


def observe(read, *, now=lambda: datetime.now(timezone.utc)):
    owner = read("/user")
    check(type(owner.get("id")) is int and owner["id"] == OWNER_ID and
          owner.get("login") == "dj-kata" and owner.get("type") == "User",
          "REMOTE_OWNER_UNVERIFIED")
    repo = read(ROOT)
    check(type(repo.get("id")) is int and repo["id"] == REPO_ID and
          repo.get("full_name") == "dj-kata/dev-workflow" and repo.get("private") is False
          and repo.get("visibility") == "public" and repo.get("default_branch") == "main" and
          type(repo.get("owner")) is dict and repo["owner"].get("id") == OWNER_ID and
          repo["owner"].get("login") == "dj-kata", "REMOTE_IDENTITY")
    main = main_ref(read(MAIN))
    wf = read(WORKFLOW)
    check(type(wf.get("id")) is int and wf["id"] == WORKFLOW_ID and
          wf.get("path") == ".github/workflows/project-requests.yml" and
          wf.get("url") == API + ROOT + f"/actions/workflows/{WORKFLOW_ID}" and
          wf.get("state") in ("active", "disabled_manually", "disabled_inactivity",
                              "disabled_fork", "deleted"), "REMOTE_IDENTITY")
    env = read(ENV)
    check(positive(env.get("id")) and env.get("name") == "project-requests" and
          env.get("url") == API + ENV, "REMOTE_IDENTITY")
    variables = exact_names(read, ROOT + "/actions/variables")
    overrides = exact_names(read, ENV + "/variables")
    check(not overrides, "REMOTE_VARIABLE_SHADOW")
    check(all(type(row.get("value")) is str for row in variables.values()), "REMOTE_SCHEMA")
    observed = {n: row["value"] for n, row in variables.items()}
    secrets = exact_names(read, ENV + "/secrets")
    policy = valid_metadata(secrets.get(POLICY))
    individual = valid_metadata(secrets.get(INDIVIDUAL))
    recovery = valid_metadata(secrets.get(RECOVERY))
    check(main_ref(read(MAIN)) == main, "REMOTE_MAIN_CHANGED")
    standing = observed.get(STANDING)
    # Missing/other value is not equivalent to intentionally false.
    standing = standing if standing in ("true", "false") else "unknown"
    ready = all(observed.get(x) == "true" for x in READY_FLAGS)
    return Snapshot(standing, policy, ready, individual, recovery, wf["state"], main, now())


def classification(snapshot, *, local_draft, known_record, last_applied):
    if snapshot.recovery_metadata or snapshot.standing == "unknown":
        return "HOLD_REMOTE_UNVERIFIED"
    if snapshot.standing == "true":
        return "HOLD_ACTIVE_OR_INCONSISTENT"
    if snapshot.policy_present:
        return "DISABLED_POLICY_METADATA_ONLY"
    if (snapshot.workflow == "active" and snapshot.individual_ready_flags
            and not local_draft and
            not known_record and not last_applied):
        return "INITIAL_DISABLED_ENV_ABSENT_OBSERVED"
    return "DISABLED_LOCAL_OR_REMOTE_RECHECK"


def snapshot_lines(snapshot, *, local_draft, known_record, last_applied, adapter):
    status = classification(snapshot, local_draft=local_draft, known_record=known_record,
                            last_applied=last_applied)
    quota = adapter.budget.report()
    latest = quota.get("latest") or {}
    remaining = quota.get("recent_remaining")
    hint = ("不明" if remaining is None else
            f"{remaining}/{latest.get('limit')}（{quota.get('age_seconds')}秒前の観測）")
    return [
        f"観測分類: {status}（反映準備・旧処理終了・承認を示しません）",
        f"観測時刻: {snapshot.observed_at.astimezone(timezone.utc).isoformat(timespec='seconds')} UTC",
        f"remote standing flag: {snapshot.standing}（取得時点の変数のみ）",
        "Environment policy metadata: " + ("存在" if snapshot.policy_present else "一覧完全取得上なし"),
        "Secret実値・repo/組織側の代替Secret・旧runのsnapshotは未確認。",
        "個別承認: " + ("関連有効化flag観測" if snapshot.individual_ready_flags else "準備未確認")
        + " / grant metadata " + ("存在（内容不明）" if snapshot.individual_metadata else "なし（Environment一覧のみ）"),
        "workflow: " + ("active観測" if snapshot.workflow == "active" else "停止等の状態観測")
        + "（旧run、未処理、個別結果は未確認）",
        "ローカル案: " + ("あり" if local_draft else "なし")
        + " / 既知コピー: " + ("あり" if known_record else "なし")
        + " / 本人適用記録: " + ("あり" if last_applied else "なし"),
        "三者は独立。remote値との一致を証明しません。実設定変更なし。",
        f"専用読取の観測残量: {hint}（確定残量ではありません）/ {quota['diagnostic']}",

        f"専用読取認証 GET試行 {adapter.calls}/{LIMIT} / 応答 {adapter.bytes_read} bytes"
        + "（匿名P19の観測とは別、追加rate_limit GETなし）",
    ]


def file_ok(fd):
    info = os.fstat(fd)
    check(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
          and stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1,
          "LOCAL_P12_UNVERIFIED")
    return info


def same_inode(fd, dirfd, name):
    expected = file_ok(fd)
    actual = os.stat(name, dir_fd=dirfd, follow_symlinks=False)
    check((expected.st_dev, expected.st_ino) == (actual.st_dev, actual.st_ino),
          "LOCAL_P12_UNVERIFIED")


def open_private_dir(path):
    check(path.is_absolute() and ".." not in path.parts and path != Path("/"),
          "LOCAL_P12_UNVERIFIED")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", flags)
    try:
        for i, part in enumerate(path.parts[1:]):
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
            info = os.fstat(fd)
            mode = stat.S_IMODE(info.st_mode)
            check(info.st_uid in (0, os.getuid()) and
                  (not mode & 0o022 or info.st_uid == 0 and mode & stat.S_ISVTX),
                  "LOCAL_P12_UNVERIFIED")
            if i == len(path.parts)-2:
                check(info.st_uid == os.getuid() and mode == 0o700,
                      "LOCAL_P12_UNVERIFIED")
        result = fd
        fd = None
        return result
    finally:
        if fd is not None:
            os.close(fd)


def verify_pending(raw):
    data = parse_json(raw)
    check(type(data) is dict and set(data) == {"version", "intake", "baseline", "attempted", "pending"}
          and type(data["version"]) is int and data["version"] == 1
          and type(data["intake"]) is list and len(data["intake"]) == 2
          and all(positive(i) for i in data["intake"])
          and type(data["attempted"]) is list and len(data["attempted"]) <= 10000,
          "LOCAL_P12_UNVERIFIED")
    baseline = data["baseline"]
    check(baseline is None or type(baseline) is list and len(baseline) == 2,
          "LOCAL_P12_UNVERIFIED")
    if baseline is not None:
        for value in baseline:
            utc(value)
    seen = set()
    for a in data["attempted"]:
        check(type(a) is dict and set(a) == {"id", "digest", "disposition", "resolved_at"}
              and positive(a["id"]) and a["id"] not in seen and type(a["digest"]) is str
              and re.fullmatch("[0-9a-f]{64}", a["digest"])
              and a["disposition"] in ("terminal", "handled"), "LOCAL_P12_UNVERIFIED")
        utc(a["resolved_at"])
        seen.add(a["id"])
    # Any non-null pending (including malformed) blocks; no reconstruction.
    check(data["pending"] is None, "LOCAL_P12_PENDING")


def future_journal_absent(p13_store):
    p13_store.check_lock()
    try:
        os.stat(FUTURE_JOURNAL, dir_fd=p13_store.fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    raise RemoteStop("LOCAL_A1B_JOURNAL_HOLD")


@contextmanager
def local_guard(p13_store, *, home=None):
    """P13 lock is already held. P12's existing lock is acquired next,
    nonblocking and read-only. Do not initialize, chmod or rewrite P12 state.
    """
    check(os.name == "posix", "LOCAL_P12_UNVERIFIED")
    import fcntl
    dfd = lock = state = None
    try:
        future_journal_absent(p13_store)
        dfd = open_private_dir((Path.home() if home is None else Path(home)) /
                               ".local/state/dev-workflow-p12")
        lock = os.open("owner.lock", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
        file_ok(lock)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RemoteStop("LOCAL_P12_BUSY") from None
        same_inode(lock, dfd, "owner.lock")
        state = os.open("state.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
        same_inode(state, dfd, "state.json")
        def read_state():
            os.lseek(state, 0, os.SEEK_SET)
            result = bytearray()
            while len(result) <= 2*1024*1024:
                part = os.read(state, min(65536, 2*1024*1024+1-len(result)))
                if not part:
                    break
                result.extend(part)
            check(len(result) <= 2*1024*1024, "LOCAL_P12_UNVERIFIED")
            return bytes(result)
        before = read_state()
        try:
            verify_pending(before)
        except RemoteStop as exc:
            if str(exc) == "LOCAL_P12_PENDING":
                raise
            raise RemoteStop("LOCAL_P12_UNVERIFIED") from None
        yield
        same_inode(lock, dfd, "owner.lock")
        same_inode(state, dfd, "state.json")
        check(read_state() == before, "LOCAL_P12_UNVERIFIED")
        future_journal_absent(p13_store)
        renewed = open_private_dir((Path.home() if home is None else Path(home)) /
                                   ".local/state/dev-workflow-p12")
        try:
            a, b = os.fstat(dfd), os.fstat(renewed)
            check((a.st_dev, a.st_ino) == (b.st_dev, b.st_ino),
                  "LOCAL_P12_UNVERIFIED")
        finally:
            os.close(renewed)
    except OSError:
        raise RemoteStop("LOCAL_P12_UNVERIFIED") from None
    finally:
        for fd in (state, lock, dfd):
            if fd is not None:
                os.close(fd)


def inspect(adapter, p13_store, *, home=None):
    # No credential provider, no network, and no probing P12 directories.
    with adapter.session() as read:
        with local_guard(p13_store, home=home):
            result = observe(read, now=adapter.budget.now)
        return result
