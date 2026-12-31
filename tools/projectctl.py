"""Owner-only P12 approval helper. Never use from an agent's working tree.

This is a client for the existing individual-approval protocol, not a new
authorization source. The worker and private ledgers remain authoritative.
"""
from __future__ import annotations

import argparse
import json
import os
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace

try:
    from .project_request_ingress import (
        API, REPOSITORY, OWNER_ID, OWNER_LOGIN, REQUEST_PREFIX, APPROVAL_PREFIX,
        MAX_COMMENT_BYTES, MAX_PAGES, IngressConfig, IngressError,
        parse_request, parse_new_request, parse_approval, _load_json, _time, _positive_id)
    from .project_api import HISTORY_REPOSITORIES, REPOSITORY_IDS, load_config
    from . import projectctl_diagnostics as diag
    from . import project_individual_control as b1
    from .project_update import _desired, _expected
except ImportError:
    from project_request_ingress import (
        API, REPOSITORY, OWNER_ID, OWNER_LOGIN, REQUEST_PREFIX, APPROVAL_PREFIX,
        MAX_COMMENT_BYTES, MAX_PAGES, IngressConfig, IngressError,
        parse_request, parse_new_request, parse_approval, _load_json, _time, _positive_id)
    from project_api import HISTORY_REPOSITORIES, REPOSITORY_IDS, load_config
    import projectctl_diagnostics as diag
    import project_individual_control as b1
    from project_update import _desired, _expected


REPO_ID = 1513457188
ENVIRONMENT = "project-requests"
SECRET = "PROJECT_REQUEST_INDIVIDUAL_APPROVALS"
WORKFLOW = "project-requests.yml"
ROOT = "repos/" + REPOSITORY
ENV_ROOT = ROOT + "/environments/" + ENVIRONMENT
TARGETS = frozenset((REPOSITORY, "dj-kata/sdvx_helper"))
GRANT_SECONDS = 600
# Read-only confirmation after a known successful POST response. No mutation retry.
POST_CONFIRM_DELAYS = (0.0, 0.5, 1.0, 2.0)
POST_CONFIRM_SECONDS = 20.0
POST_CONFIRM_FUTURE_SECONDS = 4
MAX_ATTEMPTS = 10000
MAX_JSON = 16 * 1024 * 1024
ACTIVE_STATUSES = ("queued", "in_progress", "waiting", "requested", "pending")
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
# Sensitive values and arbitrary server text are never interpolated in errors.
class Stop(Exception):
    pass


def require(condition, code="INVALID_OR_UNVERIFIED"):
    if not condition:
        raise Stop(code)


def stamp(value):
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def valid_sha(value, length):
    return type(value) is str and re.fullmatch(f"[0-9a-f]{{{length}}}", value) is not None


def utc_now():
    return datetime.now(timezone.utc)


def time_value(value):
    try:
        return _time(value)
    except IngressError:
        raise Stop("INVALID_TIME") from None


def http_json_body(result):
    """Extract only fixed status/rate-limit facts from gh api --include.

    Never pass arbitrary response headers, body or stderr to a diagnostic.
    A response without a recognizable status header is unverified, not 404.
    """
    raw = result.stdout
    if len(raw) > MAX_JSON + 32768:
        raise Stop("GH_RESPONSE_TOO_LARGE")
    # gh uses CRLF or LF between the HTTP header block and response body.
    boundary = re.search(rb"\r\n\r\n|\n\n", raw[:32772])
    require(boundary is not None, "GH_FAILED_OR_UNCERTAIN")
    header, body = raw[:boundary.start()], raw[boundary.end():]
    lines = header.splitlines()
    signature = re.fullmatch(rb"HTTP/[0-9.]+ ([0-9]{3})(?: [^\r\n]*)?", lines[0]) if lines else None
    require(len(header) <= 32768 and signature is not None, "GH_FAILED_OR_UNCERTAIN")
    status = int(signature[1])
    headers = {}
    for line in lines[1:]:
        key, delimiter, value = line.partition(b":")
        if delimiter and key.lower() in (b"retry-after", b"x-ratelimit-remaining"):
            headers[key.lower()] = value.strip()
    if status == 429 or status == 403 and (headers.get(b"retry-after")
                                           or headers.get(b"x-ratelimit-remaining") == b"0"):
        raise Stop("API_RATE_LIMIT")
    if status == 404:
        raise Stop("API_NOT_FOUND")
    if status == 401 or status == 403:
        raise Stop("API_PERMISSION")
    if 500 <= status <= 599:
        raise Stop("API_TRANSIENT")
    require(result.returncode == 0 and 200 <= status < 300, "GH_FAILED_OR_UNCERTAIN")
    return body


class ApprovalBudget:
    """P12 individual v2 only. Observe gh --include, never query /rate_limit."""
    def __init__(self):
        self.remaining = self.reset = self.observed = self.tick = None
        self.invalid = False

    def observe(self, raw):
        now, tick = time.time(), time.monotonic()
        try:
            block = re.split(rb"\r?\n\r?\n", raw[:32772], maxsplit=1)
            if len(block) != 2:
                raise ValueError
            h = {}
            for line in block[0].splitlines()[1:]:
                name, _, value = line.partition(b":")
                name = name.lower()
                if name == b"retry-after" or name in h:
                    raise ValueError
                if name.startswith(b"x-ratelimit-"):
                    h[name] = value.strip()
            if h[b"x-ratelimit-resource"] != b"core":
                raise ValueError
            def number(key):
                v = h[b"x-ratelimit-" + key]
                if not re.fullmatch(rb"(0|[1-9][0-9]{0,10})", v):
                    raise ValueError
                return int(v)
            left, reset = number(b"remaining"), number(b"reset")
            if not (0 <= left <= number(b"limit") <= 100000 and now < reset <= now+3605):
                raise ValueError
            if self.reset is not None:
                if reset != self.reset or not self.ready(1):
                    raise ValueError
                left = min(left, self.remaining - 1)
            self.remaining, self.reset, self.observed, self.tick = left, reset, now, tick
        except (ValueError, KeyError):
            self.invalid = True

    def charge(self, calls):
        # Mutating gh subcommands do not supply --include headers. Future
        # observations use min(), so this cannot increase a stale estimate.
        if self.remaining is not None:
            self.remaining -= calls

    def ready(self, reserve):
        now, tick = time.time(), time.monotonic()
        return (not self.invalid and self.remaining is not None and self.remaining >= reserve
                and self.observed <= now < self.reset and tick >= self.tick
                and abs((now-self.observed)-(tick-self.tick)) < 2)


class Gh:
    """Fixed host, owner auth context, no environment token or raw output."""

    def __init__(self, executable, directory, config_dir, *, runner=subprocess.run,
                 home=None):
        self.executable = str(executable)
        self.directory = str(directory)
        self.runner = runner
        self.budget = ApprovalBudget()
        self.env = {
            "PATH": "/usr/bin:/bin:/usr/local/bin",
            "HOME": str(home or Path.home()),
            "GH_CONFIG_DIR": str(config_dir), "GH_HOST": "github.com",
            "GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1",
            "GH_BROWSER": "false", "NO_COLOR": "1", "LC_ALL": "C.UTF-8",
            "GIT_TERMINAL_PROMPT": "0",
        }

    def _run(self, args, data=None, *, json_result=True, timeout=45, http=False, read_only=False):
        try:
            result = self.runner([self.executable, *args], input=data,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                cwd=self.directory, env=self.env, timeout=timeout,
                check=False, shell=False)
            if http:
                try:
                    body = http_json_body(result)
                except Stop:
                    self.budget.invalid = True
                    raise
                self.budget.observe(result.stdout)
            else:
                require(result.returncode == 0, "GH_FAILED_OR_UNCERTAIN")
                body = result.stdout
            if json_result:
                require(len(body) <= MAX_JSON, "GH_RESPONSE_TOO_LARGE")
                return _load_json(body.decode("utf-8", errors="strict"))
        except (OSError, subprocess.TimeoutExpired):
            self.budget.invalid = True
            raise Stop("API_TRANSIENT" if read_only else "GH_FAILED_OR_UNCERTAIN") from None
        except (subprocess.SubprocessError, IngressError, ValueError):
            raise Stop("GH_FAILED_OR_UNCERTAIN") from None

    def get(self, path, *, timeout=45):
        require(path == "user" or any(path == f"repos/{repo}" or
                path.startswith(f"repos/{repo}/") for repo in TARGETS)
                or any(re.fullmatch(r"repos/" + re.escape(repo) + r"(?:/(?:issues|pulls)/[1-9][0-9]{0,9})?", path)
                       for repo in HISTORY_REPOSITORIES),
                "GH_ENDPOINT_NOT_ALLOWED")
        # No arbitrary URLs, user interpolation into flags, or shell.
        require(".." not in path and not any(c.isspace() for c in path))
        return self._run(["api", "--hostname", "github.com",
                          "-H", "Accept: application/vnd.github+json",
                          "-H", "X-GitHub-Api-Version: 2022-11-28",
                          "--include", "--method", "GET", path], timeout=timeout, http=True, read_only=True)

    def set_grant(self, grant):
        self._run(["secret", "set", SECRET, "--env", ENVIRONMENT,
                   "--repo", "github.com/" + REPOSITORY],
                  json.dumps(grant, separators=(",", ":")).encode("utf-8"),
                  json_result=False)
        self.budget.charge(GRANT_COST)

    def post_approval(self, number, body):
        require(_positive_id(number) and body.startswith(APPROVAL_PREFIX))
        self.budget.charge(1)
        return self._run(["api", "--hostname", "github.com",
                          "-H", "Accept: application/vnd.github+json",
                          "-H", "X-GitHub-Api-Version: 2022-11-28", "--method", "POST",
                          f"{ROOT}/issues/{number}/comments", "--input", "-"],
                         json.dumps({"body": body}, separators=(",", ":")).encode("utf-8"))


@dataclass(frozen=True)
class Context:
    config: IngressConfig
    main: str
    not_before: datetime
    apply_not_before: datetime | None
    values: tuple


@dataclass(frozen=True)
class Snapshot:
    context: Context
    comments: tuple
    candidates: tuple
    conflicts: tuple
    controls: tuple = ()
    excluded: tuple = ()
    reserve: int = 0
    # Candidate IDs describe public evidence, never actual processing state.


# Shared owner core allowance: worker L/W claim threshold (160 + 100),
# plus headroom for probes, concurrent use and unobserved gh overhead.
OWNER_MARGIN = 360
FINAL_CHECK_GETS = len(ACTIVE_STATUSES) + MAX_PAGES + 1  # idle, Secret一覧、main
GRANT_COST = 5  # gh secret set: key, write, repository lookup and slack


def approval_reserve(phase, count, targets, controls):
    """Core calls *after* this phase's final gate, not a quota reservation."""
    require(count + 1 < MAX_PAGES * 100, "COMMENTS_LIMIT")
    pages = 1 + count // 100  # Includes the empty terminator on exact multiples.
    confirmation = len(POST_CONFIRM_DELAYS) * (3 + 1 + (count + 1) // 100)
    post = OWNER_MARGIN + 1 + confirmation
    if phase == "post":
        return post
    # Each following scan: owner/repo/main, 2 Variable lists, intake twice,
    # all comment pages, control queries, targets, and R24 final checks.
    scan = 3 + 2 * MAX_PAGES + 2 + pages + 3 * controls + 2 * targets + FINAL_CHECK_GETS
    idle = len(ACTIVE_STATUSES)
    grant = GRANT_COST + 2 * MAX_PAGES + idle + scan + post
    if phase == "grant":
        return grant
    require(phase == "reserve", "B1_BUDGET_HOLD")
    return MAX_PAGES + idle + scan + grant


def exact_object_pages(gh, endpoint, key, *, read=None):
    read = gh.get if read is None else read
    result = []
    expected = None
    for page in range(1, MAX_PAGES + 1):
        value = read(f"{endpoint}?per_page=100&page={page}")
        require(type(value) is dict and type(value.get("total_count")) is int
                and 0 <= value["total_count"] < MAX_PAGES * 100
                and type(value.get(key)) is list and len(value[key]) <= 100,
                "PAGINATION_INVALID")
        if expected is None:
            expected = value["total_count"]
        require(value["total_count"] == expected, "PAGINATION_CHANGED")
        result.extend(value[key])
        if len(value[key]) < 100:
            require(len(result) == expected, "PAGINATION_CHANGED")
            return tuple(result)
    raise Stop("PAGINATION_LIMIT")


def named_pages(gh, endpoint, key, *, read=None):
    result = {}
    for v in exact_object_pages(gh, endpoint, key, read=read):
        require(type(v) is dict and type(v.get("name")) is str
                and v["name"] not in result, "PAGINATION_CHANGED")
        result[v["name"]] = v
    return result


def candidate_key(envelope):
    q = envelope.request
    return q.repository, q.kind, q.number


def approval_ids(comments):
    """Conservatively avoid the owner's prior typed approval even if edited,
    stale, digest-mismatched or App-authored. Third-party comments do not veto.
    This is not a claim that the prior request ran or succeeded.
    """
    result = set()
    for c in comments:
        body = c.get("body")
        user = c.get("user")
        if (type(body) is not str or not body.startswith(APPROVAL_PREFIX)
                or type(user) is not dict or user.get("id") != OWNER_ID
                or user.get("login") != OWNER_LOGIN
                or c.get("author_association") != "OWNER"):
            continue
        require(len(body.encode("utf-8", errors="strict")) <= MAX_COMMENT_BYTES,
                "AMBIGUOUS_OWNER_APPROVAL")
        try:
            value = _load_json(body[len(APPROVAL_PREFIX):])
        except IngressError:
            # Malformed owner approval cannot safely identify which request.
            # Do not let a third-party malformed comment veto; a malformed
            # owner approval requires owner inspection before a new grant.
            raise Stop("AMBIGUOUS_OWNER_APPROVAL") from None
        require(type(value) is dict and _positive_id(value.get("request_id")),
                "AMBIGUOUS_OWNER_APPROVAL")
        result.add(value["request_id"])
    return result


class Gateway:
    """Public references, selected Variables/secret metadata and one grant/post."""

    def __init__(self, gh, *, sleep=time.sleep, monotonic=time.monotonic):
        self.gh = gh
        self.sleep = sleep
        self.monotonic = monotonic

    def owner(self):
        data = self.gh.get("user")
        require(type(data) is dict and data.get("id") == OWNER_ID
                and type(data["id"]) is int and data.get("login") == OWNER_LOGIN
                and data.get("type") == "User", "OWNER_AUTH_REQUIRED")

    def repo(self, repo, *, read=None):
        require(repo in HISTORY_REPOSITORIES)
        read=self.gh.get if read is None else read
        data = read("repos/" + repo)
        require(type(data) is dict and data.get("full_name") == repo
                and type(data.get("id")) is int and data["id"] == REPOSITORY_IDS[repo]
                and data.get("private") is False and data.get("visibility") == "public"
                and type(data.get("owner")) is dict
                and data["owner"].get("id") == OWNER_ID
                and data["owner"].get("login") == OWNER_LOGIN, "REPO_MISMATCH")
        if repo == REPOSITORY:
            require(data.get("id") == REPO_ID and data.get("default_branch") == "main",
                    "REPO_MISMATCH")

    def context(self, *, require_enabled=True):
        self.owner()
        self.repo(REPOSITORY)
        ref = self.gh.get(ROOT + "/git/ref/heads/main")
        require(type(ref) is dict and ref.get("ref") == "refs/heads/main"
                and ref.get("url") == API + "/" + ROOT + "/git/refs/heads/main"
                and type(ref.get("object")) is dict
                and ref["object"].get("type") == "commit"
                and valid_sha(ref["object"].get("sha"), 40), "MAIN_UNVERIFIED")
        raw = named_pages(self.gh, ROOT + "/actions/variables", "variables")
        # A job-level Environment override can differ from gate-time vars.
        # Reject shadowing of any used key rather than guessing precedence.
        env = named_pages(self.gh, ENV_ROOT + "/variables", "variables")
        require(not VARIABLES.intersection(env), "ENVIRONMENT_VARIABLE_OVERRIDE")
        v = {k: raw[k]["value"] for k in VARIABLES if k in raw}
        require(all(type(value) is str for value in v.values()), "CONFIG_INVALID")
        if require_enabled:
            for key in ("PROJECT_AUTOMATION_ENABLED", "PROJECT_REQUESTS_ENABLED",
                        "PROJECT_REQUESTS_ENV_READY", "PROJECT_REQUESTS_APPROVAL_READY",
                        "PROJECT_REQUEST_LEDGER_ISOLATED"):
                require(v.get(key) == "true", "CONFIG_DISABLED")
        mode = v.get("PROJECT_REQUEST_LEDGER_MODE") or "ruleset"
        require((mode == "ruleset" and v.get("PROJECT_REQUEST_LEDGER_PROTECTED") == "true")
                or (mode == "free-private-witness"
                    and v.get("PROJECT_REQUEST_LEDGER_FREE_RISK_ACCEPTED") == "true"
                    and v.get("PROJECT_REQUEST_LEDGER_PROTECTED") in (None, "", "false")),
                "CONFIG_INVALID")
        def number(key):
            value = v.get(key)
            require(type(value) is str and re.fullmatch(r"[1-9][0-9]{0,18}", value),
                    "CONFIG_INVALID")
            result = int(value)
            require(_positive_id(result), "CONFIG_INVALID")
            return result
        # This installation is the fixed, owner-configured public P9 intake.
        config = IngressConfig(REPO_ID, number("PROJECT_REQUEST_ISSUE_NUMBER"),
                               number("PROJECT_REQUEST_ISSUE_ID"))
        start = time_value(v.get("PROJECT_REQUESTS_NOT_BEFORE"))
        apply = None
        if (v.get("PROJECT_AUTOMATION_APPLY_ENABLED") == "true"
                and v.get("PROJECT_REQUESTS_APPLY_ENABLED") == "true"):
            apply = time_value(v.get("PROJECT_REQUESTS_APPLY_NOT_BEFORE"))
            require(apply >= start, "CONFIG_INVALID")
        return Context(config, ref["object"]["sha"], start, apply, tuple(sorted(v.items())))

    def intake(self, cfg, *, read=None):
        read = self.gh.get if read is None else read
        expected = f"{API}/{ROOT}/issues/{cfg.issue_number}"
        v = read(f"{ROOT}/issues/{cfg.issue_number}")
        require(type(v) is dict and v.get("id") == cfg.issue_id
                and type(v.get("id")) is int and v.get("number") == cfg.issue_number
                and type(v.get("number")) is int and v.get("url") == expected
                and v.get("repository_url") == f"{API}/{ROOT}"
                and v.get("state") == "open" and "pull_request" not in v
                and type(v.get("comments")) is int
                and 0 <= v["comments"] < MAX_PAGES * 100, "INTAKE_MISMATCH")
        return v["comments"]

    def comments(self, cfg, *, read=None, approving=False, confirming=False):
        read = self.gh.get if read is None else read
        before = self.intake(cfg, read=read)
        if approving:
            require(before + 1 < MAX_PAGES * 100, "COMMENTS_LIMIT")
        guard = ("B1_BUDGET_HOLD" if approving else
                 "APPROVAL_POST_UNCERTAIN_RATE_LIMIT" if confirming else None)
        result = []
        seen = set()
        for page in range(1, MAX_PAGES + 1):
            if guard:
                require(self.gh.budget.ready(max(1, 2 + before // 100 - page) + 1), guard)
            values = read(f"{ROOT}/issues/{cfg.issue_number}/comments?per_page=100&page={page}")
            require(type(values) is list and len(values) <= 100, "COMMENTS_INVALID")
            for c in values:
                require(type(c) is dict and _positive_id(c.get("id"))
                        and c["id"] not in seen, "COMMENTS_CHANGED")
                seen.add(c["id"])
                result.append(c)
            if guard:
                require(len(result) <= before, "COMMENTS_CHANGED")
            if len(values) < 100:
                if guard:
                    require(self.gh.budget.ready(1), guard)
                require(self.intake(cfg, read=read) == before == len(result), "COMMENTS_CHANGED")
                return tuple(result)
        raise Stop("COMMENTS_LIMIT")

    def target_ok(self, env, *, budgeted=False):
        q = env.request
        self.repo(q.repository)
        if budgeted:
            require(self.gh.budget.ready(1), "B1_BUDGET_HOLD")
        base = f"repos/{q.repository}"
        kind = "issues" if q.kind == "issue" else "pulls"
        path = f"{base}/{kind}/{q.number}"
        v = self.gh.get(path)
        require(type(v) is dict and v.get("url") == API + "/" + path
                and type(v.get("number")) is int and v["number"] == q.number
                and _positive_id(v.get("id")), "TARGET_MISMATCH")
        if q.kind == "issue":
            require("pull_request" not in v and v.get("repository_url") == API + "/" + base,
                    "TARGET_MISMATCH")
            closed_complete = v.get("state") == "closed" and v.get("state_reason") == "completed"
        else:
            b = v.get("base")
            require(type(b) is dict and type(b.get("repo")) is dict
                    and b["repo"].get("full_name") == q.repository, "TARGET_MISMATCH")
            closed_complete = v.get("state") == "closed" and v.get("merged") is True
        if time_value(v.get("updated_at")) != time_value(q.expected_revision):
            return False
        return closed_complete if q.event == "complete" else v.get("state") == "open"

    def snapshot(self, now, attempted, store=None, *, phase=None):
        context = self.context()
        comments = self.comments(context.config, approving=phase is not None)
        blocked = approval_ids(comments) | set(attempted)
        pending_checks = []
        controls = {}
        excluded = set()
        for c in comments:
            if type(c.get("body")) is not str or not c["body"].startswith(REQUEST_PREFIX):
                continue
            try:
                e = parse_request(c, context.config, now)
            except IngressError:
                if store is None:
                    continue
                try:
                    e = parse_new_request(c, context.config, now)
                except IngressError:
                    continue
            if (e.authorization != "individual" or e.comment_id in blocked
                    or e.created_at < context.not_before
                    or now + timedelta(seconds=60) >= e.created_at + timedelta(seconds=context.config.ttl_seconds)
                    or (e.request.apply and (context.apply_not_before is None
                        or e.created_at < context.apply_not_before))):
                continue
            pending_checks.append(e)

        # Count public target reads only after local filters and per-repo
        # controls, but before any remote target read. Include conflicts,
        # legacy candidates and stale targets until actually checked.
        repos = sorted({e.request.repository for e in pending_checks
                        if e.request.repository in b1.NEW})
        budget_denied = False

        def control_read(path):
            nonlocal budget_denied
            if not self.gh.budget.ready(1):
                budget_denied = True
                raise Stop("B1_BUDGET_HOLD")
            return self.gh.get(path)
        for repo in repos:
            try:
                controls[repo] = b1.read_proof(store, repo, context.main, control_read)
            except (b1.ControlError, Stop):
                require(not budget_denied, "B1_BUDGET_HOLD")
                excluded.add(repo)
        checks = [e for e in pending_checks if e.request.repository in TARGETS or
                  (e.request.repository in controls and
                   b1.eligible(controls[e.request.repository], e, context))]
        reserve = tail = 0
        if phase is not None:
            reserve = approval_reserve(phase, len(comments), len(checks), len(repos))
            # The first recheck is followed by metadata + idle before
            # reservation; each write gate repeats idle/metadata before main.
            tail = reserve + (MAX_PAGES + len(ACTIVE_STATUSES) if phase == "reserve" else FINAL_CHECK_GETS)
        candidates = []
        for i, e in enumerate(checks):
            repo = e.request.repository
            if repo in excluded:
                continue
            if phase is not None or controls:
                require(self.gh.budget.ready(tail + 2 * (len(checks) - i)), "B1_BUDGET_HOLD")
            try:
                if self.target_ok(e, budgeted=phase is not None or bool(controls)):
                    candidates.append(e)
            except Stop as exc:
                if repo not in b1.NEW or str(exc) == "B1_BUDGET_HOLD":
                    raise
                excluded.add(repo)
        if phase is not None:
            require(self.gh.budget.ready(tail), "B1_BUDGET_HOLD")
        candidates = [e for e in candidates if e.request.repository not in excluded]
        # Never guess which competing same-item request the owner means.
        grouped = {}
        for e in candidates:
            grouped.setdefault(candidate_key(e), []).append(e)
        unique = [v[0] for v in grouped.values() if len(v) == 1]
        conflicts = tuple(sorted(e.comment_id for v in grouped.values() if len(v) > 1 for e in v))
        return Snapshot(context, comments, tuple(sorted(unique, key=lambda e: e.comment_id)), conflicts,
                        tuple(controls.items()), tuple(sorted(excluded)), reserve)

    def secret_metadata(self, *, read=None):
        # List returns metadata only. A 404/auth error is NOT proof of absence.
        data = named_pages(self.gh, ENV_ROOT + "/secrets", "secrets",read=read)
        # Never start a new individual grant while a separately authorized
        # recovery setting is present. Its value cannot be read; owner must
        # finish/clear the recovery path via the existing procedure.
        require("PROJECT_REQUEST_WITNESS_RECOVERY" not in data,
                "RECOVERY_CONFIGURATION_PRESENT")
        if SECRET not in data:
            return None
        v = data[SECRET]
        for k in ("created_at", "updated_at"):
            time_value(v.get(k))
        require(time_value(v["created_at"]) <= time_value(v["updated_at"]),
                "SECRET_METADATA_INVALID")
        return [v["created_at"], v["updated_at"]]

    def idle(self):
        self._check_idle(self.gh.get)

    def _check_idle(self, read):
        # This is only a conservative public observation, not an atomic lock
        # against a newly scheduled run or proof of any receipt.
        for status in ACTIVE_STATUSES:
            value = read(f"{ROOT}/actions/workflows/{WORKFLOW}/runs?status={status}&per_page=1")
            require(type(value) is dict and type(value.get("total_count")) is int
                    and value["total_count"] >= 0 and type(value.get("workflow_runs")) is list,
                    "RUN_STATUS_UNVERIFIED")
            require(value["total_count"] == 0 and value["workflow_runs"] == [],
                    "WORKFLOW_ACTIVE_RECHECK")

    def final_write_check(self, expected_meta, main, reserve):
        # 長い再走査後、各GETの直前にも残予算を検査。mainを最後に読む。
        remaining = FINAL_CHECK_GETS

        def read(path):
            nonlocal remaining
            require(remaining > 0 and self.gh.budget.ready(reserve + remaining),
                    "B1_BUDGET_HOLD")
            remaining -= 1
            return self.gh.get(path)

        self._check_idle(read)
        require(self.secret_metadata(read=read) == expected_meta, "SECRET_METADATA_CHANGED")
        remaining = 1  # 一覧は終端まで読取済み。残る遠隔照合はmainのみ。
        require(b1.latest(read) == main, "B1_CONTROL_RECHECK")

    def set_grant(self, grant):
        try:
            self.gh.set_grant(grant)
        except Stop:
            raise Stop("SECRET_SET_UNCERTAIN") from None

    def post(self, cfg, body):
        # Never send the mutation twice. A lost response cannot be correlated to
        # a returned ID, so even an identical public body is not enough to move
        # the local journal to posted.
        try:
            return self.gh.post_approval(cfg.issue_number, body)
        except Stop as exc:
            raise Stop("APPROVAL_POST_UNCERTAIN_RATE_LIMIT" if str(exc) == "API_RATE_LIMIT"
                       else "APPROVAL_POST_UNCERTAIN_RESPONSE") from None

    @staticmethod
    def post_response_id(response, expected_body):
        require(type(response) is dict and _positive_id(response.get("id"))
                and response.get("body") == expected_body,
                "APPROVAL_POST_UNCERTAIN_RESPONSE")
        return response["id"]

    def confirm_post(self, cfg, response, expected_body, env, clock, grant_start, expiry):
        ident = self.post_response_id(response, expected_body)
        deadline = self.monotonic() + POST_CONFIRM_SECONDS
        request_expiry = env.created_at + timedelta(seconds=cfg.ttl_seconds)

        def check_budget():
            now = clock()
            require(now < expiry <= request_expiry, "APPROVAL_POST_UNCERTAIN_EXPIRED")
            require(grant_start <= now, "APPROVAL_POST_UNCERTAIN_TIMESTAMP")
            remaining = deadline - self.monotonic()
            require(remaining > 0, "APPROVAL_POST_UNCERTAIN_TIMEOUT")
            # Also bound each call by the remaining grant time, without
            # pretending elapsed monotonic time is UTC authorization time.
            return min(remaining, (expiry - now).total_seconds())

        def read(path):
            # Restrict the entire paginated snapshot (not just the sleep).
            # Each subprocess GET also receives the remaining time budget.
            if env.request.repository in b1.NEW:
                require(self.gh.budget.ready(1), "APPROVAL_POST_UNCERTAIN_RATE_LIMIT")
            value = self.gh.get(path, timeout=min(45, check_budget()))
            check_budget()
            return value

        def parsed(comment):
            """A None return means only a small, still-future timestamp."""
            require(type(comment) is dict and type(comment.get("id")) is int
                    and comment["id"] == ident and comment.get("body") == expected_body,
                    "APPROVAL_POST_UNCERTAIN_CONFLICT")
            now = clock()
            try:
                approval = parse_approval(comment, cfg, now)
            except IngressError as exc:
                if str(exc) == "INGRESS_EXPIRED_OR_FUTURE":
                    created = time_value(comment["created_at"])
                    if now < created <= now + timedelta(seconds=POST_CONFIRM_FUTURE_SECONDS):
                        require(grant_start <= created < expiry,
                                "APPROVAL_POST_UNCERTAIN_WINDOW")
                        # Do not skew the time used by the strict parser.
                        # Wait only for the actual clock to catch up, then
                        # re-read the exact comment and revalidate everything.
                        return None
                    raise Stop("APPROVAL_POST_UNCERTAIN_TIMESTAMP") from None
                raise Stop("APPROVAL_POST_UNCERTAIN_METADATA") from None
            require(approval.request_id == env.comment_id and approval.digest == env.digest
                    and approval.created_at >= env.created_at,
                    "APPROVAL_POST_UNCERTAIN_CONFLICT")
            require(grant_start <= approval.created_at < expiry,
                    "APPROVAL_POST_UNCERTAIN_WINDOW")
            return approval

        def handle_read_failure(exc, *, direct):
            code = str(exc)
            if code.startswith("APPROVAL_POST_UNCERTAIN_"):
                raise exc
            check_budget()
            if code == "API_RATE_LIMIT":
                raise Stop("APPROVAL_POST_UNCERTAIN_RATE_LIMIT") from None
            if direct and code == "API_NOT_FOUND":
                # Successful response identified the comment; a direct GET
                # may still return 404 until replication catches up.
                return "APPROVAL_POST_UNCERTAIN_NOT_VISIBLE"
            if code == "COMMENTS_CHANGED":
                return "APPROVAL_POST_UNCERTAIN_LIST_CHANGED"
            if code == "API_TRANSIENT":
                return "APPROVAL_POST_UNCERTAIN_READBACK"
            # Auth, ambiguous transport, malformed response, and all other
            # unknown read outcomes stop. They are never treated as absence.
            raise Stop("APPROVAL_POST_UNCERTAIN_READBACK") from None

        reason = "APPROVAL_POST_UNCERTAIN_NOT_VISIBLE"
        for delay in POST_CONFIRM_DELAYS:
            remaining = check_budget()
            if remaining <= delay:
                require((expiry-clock()).total_seconds() > delay,
                        "APPROVAL_POST_UNCERTAIN_EXPIRED")
                raise Stop("APPROVAL_POST_UNCERTAIN_TIMEOUT")
            if delay:
                self.sleep(delay)
            try:
                exact = read(f"{ROOT}/issues/comments/{ident}")
            except Stop as exc:
                reason = handle_read_failure(exc, direct=True)
                continue
            direct = parsed(exact)
            if direct is None:
                reason = "APPROVAL_POST_UNCERTAIN_TIMESTAMP"
                continue
            try:
                comments = self.comments(cfg, read=read, confirming=env.request.repository in b1.NEW)
            except Stop as exc:
                reason = handle_read_failure(exc, direct=False)
                continue
            by_id = [c for c in comments if c["id"] == ident]
            matches = [c for c in comments if c.get("body") == expected_body]
            if not by_id and not matches:
                reason = "APPROVAL_POST_UNCERTAIN_NOT_VISIBLE"
                continue
            require(len(matches) <= 1, "APPROVAL_POST_UNCERTAIN_DUPLICATE")
            require(len(by_id) == len(matches) == 1 and matches[0]["id"] == ident,
                    "APPROVAL_POST_UNCERTAIN_CONFLICT")
            # The same owner might manually post a semantically identical
            # approval with different JSON formatting. The preflight already
            # blocks such IDs; keep that protection in the post readback too.
            try:
                other_owner_ids = approval_ids(c for c in comments if c["id"] != ident)
            except Stop:
                raise Stop("APPROVAL_POST_UNCERTAIN_METADATA") from None
            require(env.comment_id not in other_owner_ids,
                    "APPROVAL_POST_UNCERTAIN_DUPLICATE")
            listed = parsed(matches[0])
            if listed is None:
                reason = "APPROVAL_POST_UNCERTAIN_TIMESTAMP"
                continue
            require(listed == direct, "APPROVAL_POST_UNCERTAIN_METADATA")
            check_budget()
            return listed
        raise Stop(reason)


class StateStore:
    """One persistent journal and a kernel lock. No secret values stored.

    Production is WSL/Linux on an owner-only local filesystem; Windows
    locking is also exercised by synthetic tests. Never delete the lockfile.
    """

    def __init__(self, directory):
        self.directory = Path(directory)
        self.path = self.directory / "state.json"
        self.lock_path = self.directory / "owner.lock"
        self.locked = False

    def _private(self, path, *, is_dir=False):
        s = path.lstat()
        require(stat.S_ISDIR(s.st_mode) if is_dir else stat.S_ISREG(s.st_mode),
                "STATE_NOT_PRIVATE")
        if os.name != "nt":
            require(s.st_uid == os.getuid() and s.st_mode & 0o077 == 0, "STATE_NOT_PRIVATE")
        if not is_dir:
            require(s.st_nlink == 1, "STATE_NOT_PRIVATE")

    @contextmanager
    def lock(self):
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._private(self.directory, is_dir=True)
        if self.lock_path.exists() or self.lock_path.is_symlink():
            self._private(self.lock_path)
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(self.lock_path, flags, 0o600)
        locked = False
        try:
            if os.name == "nt":
                import msvcrt
                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"\0")
                os.lseek(fd, 0, os.SEEK_SET)
                try:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                except OSError:
                    raise Stop("OWNER_CLI_BUSY") from None
            else:
                import fcntl
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    raise Stop("OWNER_CLI_BUSY") from None
            locked = self.locked = True
            yield self
        finally:
            self.locked = False
            if locked:
                if os.name == "nt":
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def load(self):
        require(self.locked, "STATE_NOT_LOCKED")
        if not self.path.exists() and not self.path.is_symlink():
            return None
        self._private(self.path)
        require(self.path.stat().st_size <= 2 * 1024 * 1024, "STATE_INVALID")
        try:
            data = _load_json(self.path.read_text(encoding="utf-8"))
        except (OSError, IngressError, UnicodeError):
            raise Stop("STATE_INVALID") from None
        self.validate(data)
        return data

    @staticmethod
    def _metadata(value):
        if value is not None:
            require(type(value) is list and len(value) == 2, "STATE_INVALID")
            for x in value:
                time_value(x)

    @classmethod
    def validate(cls, value):
        require(type(value) is dict and set(value) == {"version", "intake", "baseline", "attempted", "pending"}
                and type(value["version"]) is int and value["version"] == 1
                and type(value["intake"]) is list and len(value["intake"]) == 2
                and all(_positive_id(x) for x in value["intake"])
                and type(value["attempted"]) is list and len(value["attempted"]) <= MAX_ATTEMPTS,
                "STATE_INVALID")
        cls._metadata(value["baseline"])
        seen = set()
        for attempt in value["attempted"]:
            require(type(attempt) is dict
                    and set(attempt) == {"id", "digest", "disposition", "resolved_at"}
                    and _positive_id(attempt["id"]) and attempt["id"] not in seen
                    and valid_sha(attempt["digest"], 64)
                    and attempt["disposition"] in ("terminal", "handled"), "STATE_INVALID")
            time_value(attempt["resolved_at"])
            seen.add(attempt["id"])
        p = value["pending"]
        if p is not None:
            require(type(p) is dict and set(p) == {"request_id", "digest", "stage", "approval_id", "after_meta", "expires_at"}
                    and _positive_id(p["request_id"]) and p["request_id"] not in seen
                    and len(seen) < MAX_ATTEMPTS and valid_sha(p["digest"], 64)
                    and p["stage"] in ("reserved", "secret_written", "posted"), "STATE_INVALID")
            time_value(p["expires_at"])
            cls._metadata(p["after_meta"])
            if p["stage"] == "reserved":
                require(p["after_meta"] is None and p["approval_id"] is None, "STATE_INVALID")
            elif p["stage"] == "secret_written":
                require(p["after_meta"] is not None and p["approval_id"] is None, "STATE_INVALID")
            else:
                require(p["after_meta"] is not None and _positive_id(p["approval_id"]), "STATE_INVALID")

    def save(self, value):
        require(self.locked, "STATE_NOT_LOCKED")
        self.validate(value)
        if self.path.exists() or self.path.is_symlink():
            self._private(self.path)
        fd, temp = tempfile.mkstemp(dir=self.directory, prefix=".state-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(value, stream, sort_keys=True, separators=(",", ":"))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, self.path)
            if os.name != "nt":
                dfd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(dfd)
                finally:
                    os.close(dfd)
        finally:
            if os.path.exists(temp):
                os.unlink(temp)


def configuration_identity(ctx):
    return [ctx.config.issue_number, ctx.config.issue_id]


def attempted_ids(state):
    return {x["id"] for x in state["attempted"]}


def display_candidate(e, ttl_seconds):
    """Render the validated request using the existing worker's field plan.

    A local view of the reviewed public config supplies option *names*, not
    live Private Project option IDs. _desired/_expected only map codes to
    options and template text; the same plan logic can therefore be shared
    without a Project lookup or introducing a second event policy.
    """
    q = e.request
    config = load_config()
    schema = SimpleNamespace(fields={
        key: SimpleNamespace(options=spec["options"])
        for key, spec in config.fields.items() if "options" in spec
    })
    expected = _expected(config, schema, q)
    # Ingress accepts existing items only (register=none, no category input).
    # This is the same category argument that execute() uses in that path.
    desired = _desired(config, schema, q, q.category)
    operations = {
        "working": "作業開始・進行中",
        "review": "レビュー依頼",
        "verification": "実機確認依頼",
        "decision": "判断依頼",
        "resume": "指摘後の作業再開",
        "complete": "完了反映",
    }
    lines = [
        f"{q.repository} #{q.number}（{'Issue' if q.kind == 'issue' else 'PR'}）",
        f"  操作: {operations[q.event]} ({q.event})",
        "  実行モード: " + ("実更新（APPLY）" if q.apply else "ドライラン（DRY RUN：Projectを書き換えない）"),
        "  承認方式: 個別承認",
        f"  報告元（自己申告）: {e.reported_agent or '不明・未申告'}",
        "  期待値 → 更新予定（Private Projectの現在値ではありません）",
    ]
    for key in ("status", "category", "action", "next_step"):
        before = expected[key]
        if key not in desired:
            after = "（維持）"
        elif desired[key] is None:
            after = "（空欄にする）"
        else:
            after = desired[key]
        lines.append(f"    {config.fields[key]['name']}: {before if before is not None else '（空欄）'} → {after}")
    resolved = q.resolved_action
    if resolved is not None:
        lines.append("  解消申告された本人の対応: " + schema.fields["action"].options[resolved])
    lines.extend((
        f"  要求ID (request={e.comment_id})",
        f"  revision: {q.expected_revision}",
        f"  digest: {e.digest}",
        f"  要求作成: {diag.time_pair(e.created_at)}",
        f"  要求期限: {stamp(e.created_at + timedelta(seconds=ttl_seconds))} / "
        f"{diag.time_pair(e.created_at + timedelta(seconds=ttl_seconds))}",
        "  個別grantは承認後最長10分、要求期限まで。残り60秒以下は承認不可。",
    ))
    return "\n".join(lines)


class Controller:
    """Holds the journal lock throughout owner interaction and any writes."""

    def __init__(self, gateway, store, *, clock=utc_now, ask=input, output=print,
                 result_client=None):
        self.result_client = result_client
        self.g = gateway
        self.store = store
        self.clock = clock
        self.ask = ask
        self.out = output
        self.failure_phase = "local"

    def record_stop(self, code):
        try:
            diag.write_record(self.store, "last-diagnostic.json",
                              {"version": 1, "code": diag.fixed_code(code),
                               "phase": self.failure_phase, "at": stamp(self.clock())})
        except Exception:
            self.out("ローカル停止記録を書き込めませんでした（状態journalは変更していません）。")

    def show_last_stop(self):
        try:
            d = diag.read_record(self.store, "last-diagnostic.json")
            if d is None:
                return
            require(type(d) is dict and set(d) == {"version", "code", "phase", "at"}
                    and type(d["version"]) is int and d["version"] == 1
                    and type(d["code"]) is str and d["code"] in diag.DESCRIPTIONS
                    and type(d["phase"]) is str and d["phase"] in diag.PHASES)
            moment = time_value(d["at"])
            self.out("最後のローカル停止記録（今回の状態とは限りません）："
                     + diag.describe(d["code"]))
            self.out(f"記録段階：{diag.PHASES[d['phase']]} / {diag.time_pair(moment)}")
        except Exception:
            self.out("ローカル停止記録を確認できません（状態journalとは別の参考情報です）。")

    def record_post_response(self, pending, ident):
        # Evidence is advisory only. The authoritative v1 pending row stays
        # secret_written, approval_id=None until all readback checks succeed.
        try:
            diag.write_record(self.store, "post-evidence.json", {
                "version": 1, "request_id": pending["request_id"], "digest": pending["digest"],
                "approval_id": ident, "expires_at": pending["expires_at"],
                "recorded_at": stamp(self.clock()),
            })
        except Exception:
            raise Stop("APPROVAL_POST_UNCERTAIN_EVIDENCE") from None

    def show_post_response(self, pending, intake):
        if pending["stage"] != "secret_written":
            return
        try:
            d = diag.read_record(self.store, "post-evidence.json")
            if d is None:
                return
            require(type(d) is dict and set(d) == {
                "version", "request_id", "digest", "approval_id", "expires_at", "recorded_at"}
                and type(d["version"]) is int and d["version"] == 1
                and _positive_id(d["request_id"]) and _positive_id(d["approval_id"])
                and valid_sha(d["digest"], 64))
            recorded = time_value(d["recorded_at"])
            time_value(d["expires_at"])
            if (d["request_id"], d["digest"], d["expires_at"]) != (
                    pending["request_id"], pending["digest"], pending["expires_at"]):
                return  # stale sidecar from an earlier attempt
            self.out(f"POST応答ID（未検証）：{d['approval_id']} / {diag.time_pair(recorded)}")
            self.out(f"公開参照候補（確認未完了）: https://github.com/{REPOSITORY}/issues/{intake}#issuecomment-{d['approval_id']}")
        except Exception:
            self.out("POST応答のローカル参考記録を確認できません。再投稿しないでください。")

    def confirm(self, prompt, phrase):
        try:
            return self.ask(prompt + f"\n確認文字列 {phrase} : ") == phrase
        except (EOFError, KeyboardInterrupt):
            return False

    def initialize(self):
        require(self.store.load() is None, "STATE_ALREADY_EXISTS")
        ctx = self.g.context()
        self.g.intake(ctx.config)
        baseline = self.g.secret_metadata()
        self.g.idle()
        self.out(f"初回設定：固定受付 {REPOSITORY}#{ctx.config.issue_number}。現行の個別grant "
                 + ("あり（値は読取不可）" if baseline else "なし"))
        self.out("以前の手動grant・承認・未確定処理を本人が非公開で確認してください。")
        self.out("既存の有効な承認や処理中要求を残したまま移行しないでください。")
        if not self.confirm(
            "この固定受付を確認し、以前のgrantは処理結果確定または本人による明示処置済みで、"
            "旧処理が動作しないことを確認。今後このowner専用状態dir以外から"
            "個別grantを更新しないことに同意しますか？（設定変更・投稿なし）", "INITIALIZE"):
            return "CANCELLED"
        require(self.g.context() == ctx and self.g.secret_metadata() == baseline,
                "INITIALIZATION_STATE_CHANGED")
        self.g.idle()
        self.store.save({"version": 1, "intake": configuration_identity(ctx),
                         "baseline": baseline, "attempted": [], "pending": None})
        self.out("初期状態を記録しました。Secretとコメントは未変更です。")
        return "INITIALIZED"

    def get_state(self):
        state = self.store.load()
        require(state is not None, "INITIALIZATION_REQUIRED")
        return state

    def show_pending(self, state):
        p = state["pending"]
        if p is None:
            self.out("ローカル保留なし（Project/Private台帳の状態を意味しない）。")
            return
        self.out(f"保留中 request={p['request_id']} digest={p['digest']} "
                 f"stage={p['stage']} expires={p['expires_at']}")
        grant_expiry = time_value(p["expires_at"])
        seconds = max(0, int((grant_expiry-self.clock()).total_seconds()))
        self.out("個別grant期限：" + diag.time_pair(grant_expiry)
                 + ("（発行確認なし）" if p["stage"] == "reserved" else ""))
        if self.clock() >= grant_expiry:
            self.out("期限経過（解除の十分条件ではありません）。")
        else:
            self.out(f"期限まで約{seconds//60}分{seconds%60}秒。")
        intake = state["intake"][0]
        self.out(f"要求: https://github.com/{REPOSITORY}/issues/{intake}#issuecomment-{p['request_id']}")
        if p["approval_id"] is not None:
            self.out(f"確認済み承認: https://github.com/{REPOSITORY}/issues/{intake}#issuecomment-{p['approval_id']}")
        self.show_post_response(p, intake)
        self.out(f"公開実行一覧（個別成功の証拠ではない）: https://github.com/{REPOSITORY}/actions/workflows/{WORKFLOW}")
        self.out("処理結果は未確定。scan成功、投稿成功、期限経過だけでは保留を解除しません。")
        self.out("再承認・再投稿・Secret再設定は行わないでください。")
        if p["stage"] == "posted":
            self.out("次の操作：本人がPrivate正本の終端と実Project状態・実行中/待機run・Secretメタデータを照合し、TERMINAL条件を満たすことを確認。")
        else:
            self.out("次の操作：本人がPrivate正本・実Projectと実行中/待機runを確認。未確認POSTの状態からTERMINAL解除はできません。")
        self.out("HANDLEDは旧grantが失効または本人撤回済みで、本人が不明状態を正規処置した場合のみ。成功確認の代用ではありません。")

    def status(self):
        state = self.get_state()
        self.show_pending(state)
        self.show_last_stop()
        for name in b1.NEW:
            try:
                rec = b1.floor(self.store, name)
                if rec is not None:
                    row = rec["proof"]["row"]
                    status = ("停止完了（本人確認時点）" if rec["drained"] else
                              "停止開始・未排出" if row["phase"] == "disabled" else "世代受入済み")
                    self.out(f"{name} G{row['generation']} {row['phase']} {status}（ローカル記録のみ）")
            except b1.ControlError:
                self.out(f"{name}: B1_CONTROL_RECHECK 世代記録を確認できません。")
        # status is local only: no secret fetch, no actual receipt inference.
        return "PENDING" if state["pending"] else "READY"

    def resolve(self, *, selected=None, expected_evidence=None):
        state = self.get_state()
        p = state["pending"]
        require(p is not None, "NO_PENDING_GRANT")
        if expected_evidence is None:
            self.show_pending(state)
        ctx = self.g.context(require_enabled=False)
        require(configuration_identity(ctx) == state["intake"], "INTAKE_CHANGED")
        self.g.intake(ctx.config)
        current = self.g.secret_metadata()
        self.g.idle()
        # The local client has no P10 evidence. Owner attestation is explicit,
        # not a button to consider any public Workflow success terminal.
        choice = selected if selected is not None else self.ask("本人が非公開で確認した結果: "
                          "1=終端記録・実状態を確認済み、"
                          "2=本人による正規処置済み（不明を成功扱いしない）、その他=取消 : ")
        if choice == "1":
            require(p["stage"] == "posted" and p["after_meta"] == current,
                    "TERMINAL_PATH_UNVERIFIED")
            phrase = "TERMINAL"
            message = "対象要求のPrivate台帳の終端とProject実状態を本人が照合し、旧処理が再開しないことを確認しましたか？"
            disposition = "terminal"
        elif choice == "2":
            # In an uncertain path, require the issued grant to have expired
            # or have been removed by owner AND attested appropriate handling.
            require(current is None or self.clock() >= time_value(p["expires_at"]),
                    "OLD_GRANT_MAY_STILL_BE_ACTIVE")
            phrase = "HANDLED"
            message = ("不明な要求を成功扱いせず、既存手順で確認・処置し、保留/未確定の問題を解消しましたか？ "
                       "以前のgrantが無効で、他の有効な手動grant・未確定処理がなく、上書きしてよいことを確認してください。")
            disposition = "handled"
        else:
            return "CANCELLED"
        if not self.confirm(message, phrase):
            return "CANCELLED"
        require(self.g.context(require_enabled=False) == ctx and self.g.secret_metadata() == current,
                "DISPOSITION_STATE_CHANGED")
        self.g.idle()
        if selected == "1":
            # The integrated suggestion is not the final evidence. Repeat
            # the read-only lookup after the owner entered TERMINAL, before
            # the existing durable resolution. No auto-resolution.
            try:
                from .project_result_client import print_result, terminal_evidence_key
            except ImportError:
                from project_result_client import print_result, terminal_evidence_key
            self.out("TERMINAL入力後の証拠を再照合中。")
            evidence=self.result_client.inquire(self.g,state,wait=False,clock=self.clock,progress=self.out)
            # Reject malformed/changed evidence before rendering it as an
            # eligible terminal. The fixed stop cannot leak arbitrary fields.
            require(expected_evidence is not None
                    and terminal_evidence_key(state,evidence)==expected_evidence,
                    "P10_RESOLUTION_RECHECK")
            require(print_result(self.out,state,evidence,self.clock),"P10_RESOLUTION_RECHECK")
            require(self.g.context(require_enabled=False) == ctx and self.g.secret_metadata() == current,
                    "DISPOSITION_STATE_CHANGED")
            self.g.idle()
            require(self.store.load()==state,"P10_RESOLUTION_RECHECK")
        state["baseline"] = current
        state["attempted"].append({"id": p["request_id"], "digest": p["digest"],
                                   "disposition": disposition,
                                   "resolved_at": stamp(self.clock())})
        state["pending"] = None
        self.store.save(state)
        self.out("本人確認によるローカル保留解除を記録しました。Project・台帳・Secretは変更していません。")
        return "RESOLVED"

    def _preflight_write(self, repo, expected_meta):
        # 旧経路の順序は維持。B1はidle中の変更もmetadata照合に含め、
        # その後に候補・制御を再走査し、最終確認を独立に行う。
        if repo in b1.NEW:
            self.g.idle()
        require(self.g.secret_metadata() == expected_meta, "SECRET_METADATA_CHANGED")
        if repo not in b1.NEW:
            self.g.idle()

    def _recheck(self, state, previous, chosen, phase):
        target = chosen.request.repository
        options = {"phase": phase} if target in b1.NEW else {}
        snapshot = self.g.snapshot(self.clock(), attempted_ids(state), self.store, **options)
        require(snapshot.context == previous.context and
                configuration_identity(snapshot.context) == state["intake"],
                "REQUEST_CONTEXT_CHANGED")
        if target in b1.NEW:
            require(target in dict(previous.controls) and target not in snapshot.excluded
                    and dict(previous.controls)[target] == dict(snapshot.controls).get(target),
                    "B1_CONTROL_RECHECK")
        require(chosen in snapshot.candidates, "REQUEST_CHANGED_OR_CONFLICT")
        if target in b1.NEW and phase in ("grant", "post"):
            # 候補走査中のmain移動も検出。以降送信まではローカル照合のみ。
            # 最終GETと書込みの原子性はなく、workerでも独立に再検証する。
            expected = state["baseline"] if phase == "grant" else state["pending"]["after_meta"]
            self.g.final_write_check(expected, previous.context.main, snapshot.reserve)
            record = b1.floor(self.store, target)
            require(record is not None and record["proof"] == dict(previous.controls)[target]
                    and record["expiry"] is not None
                    and time_value(record["expiry"]) >= time_value(state["pending"]["expires_at"])
                    and self.store.load() == state, "B1_CONTROL_RECHECK")
            require(self.g.gh.budget.ready(snapshot.reserve), "B1_BUDGET_HOLD")
        return snapshot

    def approve(self):
        self.failure_phase = "before_secret"
        state = self.get_state()
        if state["pending"] is not None:
            self.show_pending(state)
            raise Stop("PENDING_GRANT_BLOCKS_APPROVAL")
        require(len(state["attempted"]) < MAX_ATTEMPTS, "JOURNAL_LIMIT")
        first = self.g.snapshot(self.clock(), attempted_ids(state), self.store)
        require(configuration_identity(first.context) == state["intake"], "INTAKE_CHANGED")
        require(self.g.secret_metadata() == state["baseline"], "SECRET_METADATA_CHANGED")
        self.out("公開情報上の承認候補（未処理・未適用の証明ではありません）。")
        for name in first.excluded:
            self.out(f"{name}: B1_CONTROL_RECHECK 制御未受入・停止中または照合不能、承認対象外。")
        for ident in first.conflicts:
            self.out(f"同一項目に複数の有効候補のため除外: request={ident}")
        for idx, e in enumerate(first.candidates, 1):
            self.out(f"[{idx}] " + display_candidate(e, first.context.config.ttl_seconds))
            if e.request.repository in b1.NEW:
                proof = dict(first.controls)[e.request.repository]
                self.out(f"個別限定 G{proof['row']['generation']} {proof['row']['phase']} "
                         f"境界 {proof['merged_at']} / main {first.context.main}")
        if not first.candidates:
            self.out("承認可能な公開候補なし。Private状態は未確認です。")
            return "NO_CANDIDATE"
        if len(first.candidates) == 1:
            chosen = first.candidates[0]
        else:
            choice = self.ask("承認する候補番号（空欄/その他=取消）: ")
            if not re.fullmatch(r"[1-9][0-9]{0,4}", choice):
                return "CANCELLED"
            index = int(choice) - 1
            if index >= len(first.candidates):
                return "CANCELLED"
            chosen = first.candidates[index]
            self.out("選択した候補:\n" + display_candidate(chosen, first.context.config.ttl_seconds))
        repo = chosen.request.repository
        require(repo in TARGETS or (repo in b1.NEW and repo in dict(first.controls)), "TARGET_MISMATCH")
        if chosen.request.event=="resume":
            self.out("レビュー指摘による作業再開は、レビュー合格・マージ承認を意味しません。")
        self.out("旧要求の状態・本人対応の解消を本人が確認し、期待条件が妥当と判断した場合のみ承認してください。")
        if not self.confirm(f"表示した request={chosen.comment_id} に個別grantを設定し、直接承認を1件投稿しますか？",
                            "APPROVE"):
            return "CANCELLED"
        checked = self._recheck(state, first, chosen, "reserve")
        require(self.g.secret_metadata() == state["baseline"], "SECRET_METADATA_CHANGED")
        self.g.idle()

        now = self.clock()
        grant_start = max(first.context.not_before, now - timedelta(minutes=2))
        expiry = min(now + timedelta(seconds=GRANT_SECONDS),
                     chosen.created_at + timedelta(seconds=first.context.config.ttl_seconds))
        require(grant_start <= now and expiry > now + timedelta(seconds=60)
                and expiry <= grant_start + timedelta(days=1), "APPROVAL_WINDOW_INVALID")
        grant = {"version": 1, "not_before": stamp(grant_start), "expires_at": stamp(expiry),
                 "approvals": [{"request_id": chosen.comment_id, "digest": chosen.digest,
                                "decision": "approve"}]}
        if repo in b1.NEW:
            require(self.g.gh.budget.ready(checked.reserve), "B1_BUDGET_HOLD")
            grant = b1.issue(dict(first.controls)[repo], chosen, first.context, now, expiry)
            grant_start = time_value(grant["not_before"])
        # Reserve durably BEFORE either write. No error path clears this.
        pending = {"request_id": chosen.comment_id, "digest": chosen.digest,
                   "stage": "reserved", "approval_id": None, "after_meta": None,
                   "expires_at": stamp(expiry)}
        state["pending"] = pending
        self.store.save(state)
        # Recheck after durable reservation as well; a newly visible scheduled
        # run or changed metadata must not cause a grant overwrite.
        self._preflight_write(repo, state["baseline"])
        require(self.clock() + timedelta(seconds=60) < expiry, "APPROVAL_EXPIRED_BEFORE_GRANT")
        if repo in b1.NEW:
            record = b1.floor(self.store, repo)
            require(record is not None and record["proof"] == dict(first.controls)[repo],
                    "B1_CONTROL_RECHECK")
            record["expiry"] = stamp(max(expiry, time_value(record["expiry"]) if record["expiry"] else expiry))
            b1.save(self.store, repo, record)
            b1.mark_v2(self.store)
            self._recheck(state, first, chosen, "grant")
            require(now <= self.clock() < expiry - timedelta(seconds=60),
                    "APPROVAL_EXPIRED_BEFORE_GRANT")
        self.failure_phase = "secret_setting"
        self.g.set_grant(grant)
        after = self.g.secret_metadata()
        # Metadata is NOT a readback of the secret value or a CAS. With
        # unchanged metadata we cannot even observe a new write: stop.
        require(after is not None and time_value(after[1]) >= grant_start,
                "SECRET_WRITE_UNVERIFIED")
        if state["baseline"] is not None:
            require(after[0] == state["baseline"][0]
                    and time_value(after[1]) > time_value(state["baseline"][1]),
                    "SECRET_WRITE_UNVERIFIED")
        pending["stage"] = "secret_written"
        pending["after_meta"] = after
        self.store.save(state)
        self.failure_phase = "after_secret"

        if repo not in b1.NEW:
            self._recheck(state, first, chosen, "post")
        self._preflight_write(repo, after)
        require(self.clock() < expiry, "APPROVAL_EXPIRED_BEFORE_POST")
        if repo in b1.NEW:
            self._recheck(state, first, chosen, "post")
            require(now <= self.clock() < expiry, "APPROVAL_EXPIRED_BEFORE_POST")
        body = APPROVAL_PREFIX + json.dumps({"request_id": chosen.comment_id,
                "digest": chosen.digest}, separators=(",", ":"))
        self.failure_phase = "post"
        response = self.g.post(first.context.config, body)
        self.record_post_response(pending, self.g.post_response_id(response, body))
        approved = self.g.confirm_post(first.context.config, response, body, chosen, self.clock, grant_start, expiry)
        require(grant_start <= approved.created_at < expiry, "APPROVAL_POST_UNCERTAIN_WINDOW")
        if repo in b1.NEW:
            require(b1.GrantV2.parse(json.dumps(grant)).allows(chosen, approved, self.clock()),
                    "APPROVAL_POST_UNCERTAIN_WINDOW")
        ident = approved.comment_id
        pending["stage"] = "posted"
        pending["approval_id"] = ident
        self.store.save(state)
        self.out(f"承認コメントを確認: {API.replace('api.github.com', 'github.com')}/{REPOSITORY}/issues/{first.context.config.issue_number}#issuecomment-{ident}")
        self.out("投稿成功は個別処理成功ではありません。本人確認または明示処置まで次のgrantは保留します。")
        if self.result_client is None:
            self.show_pending(state)
        return "POSTED_PENDING"

    def result(self, *, wait=False, menu=False):
        # Read-only lookups may be repeated for *any* pending stage. Never
        # move the stage to posted or change the grant or journal here.
        state = self.get_state()
        if state["pending"] is None:
            self.out("ローカル保留なし。個別結果の照会対象はありません。")
            return "NO_PENDING_RESULT"
        require(self.result_client is not None, "P10_RESULT_READER_NOT_CONFIGURED")
        try:
            from .project_result_client import print_result, terminal_evidence_key
        except ImportError:
            from project_result_client import print_result, terminal_evidence_key
        self.out("個別結果を読取専用で照会中。中断しても保留は残ります。")
        evidence=self.result_client.inquire(self.g,state,wait=wait,clock=self.clock,progress=self.out)
        eligible=print_result(self.out,state,evidence,self.clock)
        expected_evidence=terminal_evidence_key(state,evidence)
        if menu and eligible and expected_evidence is not None:
            # Reuse the original owner-attested TERMINAL checks. Even
            # complete evidence is only a suggestion, never an auto-clear.
            return self.resolve(selected="1",expected_evidence=expected_evidence)
        if menu:
            self.out("保留は維持しました。正規処置が必要な場合は本人が確認し resolve を実行してください。")
            # Never lead the owner from a failed/unknown observation to
            # HANDLED as ordinary success. Keep the explicitly chosen
            # existing manual disposition available from a shortcut.
            try:
                if state["pending"]["stage"]=="posted":
                    choice=self.ask("別経路で終端・実状態を独立確認した場合のみ R で手動確認へ（その他は保留のまま終了）: ")
                    if choice=="R":
                        return self.resolve()
                else:
                    choice=self.ask("旧grant失効/撤回と正規処置を本人が確認済みの場合のみ H で手動確認へ（その他は保留のまま終了）: ")
                    if choice=="H":
                        return self.resolve(selected="2")
            except (EOFError,KeyboardInterrupt):
                pass
        return "PENDING"

    def _approve_and_result(self, *, menu=False):
        result=self.approve()
        if result=="POSTED_PENDING" and self.result_client is not None:
            return self.result(wait=True,menu=menu)
        return result

    def run(self, action):
        with self.store.lock():
            self.failure_phase = "local"
            try:
                return self._run_locked(action)
            except (Exception, KeyboardInterrupt) as exc:
                code = diag.fixed_code(str(exc)) if isinstance(exc, (Stop, b1.ControlError)) else "UNKNOWN_RECHECK"
                # Never let optional diagnostics change the journal or failure
                # disposition. Status itself remains local read-only.
                if action != "status":
                    self.record_stop(code)
                    try:
                        state = self.store.load()
                        if state is not None and state["pending"] is not None:
                            self.show_pending(state)
                    except Exception:
                        self.out("ローカル保留状態を確認できません。再操作せず本人が確認してください。")
                self.out(f"停止段階：{diag.PHASES[self.failure_phase]}")
                raise Stop(code) from None

    def _run_locked(self, action):
        if action in ("control-accept", "control-recover", "control-drained"):
            return b1.accept(self, action)
        if action == "menu":
            # Normal shortcut: no ID copy, default approve for ready state.
            state = self.store.load()
            if state is None:
                self.out("初回移行にはinitializeが必要です。")
                return self.initialize()
            if state["pending"] is not None:
                return self.result(wait=True,menu=True) if self.result_client is not None else self.resolve()
            return self._approve_and_result(menu=True)
        return {"initialize": self.initialize, "status": self.status,
                "resolve": self.resolve, "approve": self._approve_and_result,
                "result": self.result, "wait": lambda: self.result(wait=True)}[action]()


def private_home_directory(directory):
    """Production only: require a private directory, never a repo path."""
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    s = directory.lstat()
    require(stat.S_ISDIR(s.st_mode) and not directory.is_symlink()
            and s.st_uid == os.getuid() and s.st_mode & 0o077 == 0,
            "OWNER_DIRECTORY_NOT_PRIVATE")


def run_entrypoint(args):
    try:
        require(os.name == "posix" and sys.platform.startswith("linux"), "USE_OWNER_WSL")
        require(sys.stdin.isatty() and sys.stdout.isatty(), "INTERACTIVE_OWNER_REQUIRED")
        # Dedicated owner-only local execution context. Never consume agent
        # environment tokens or search the working directory/PATH for gh.
        require(not any(os.environ.get(key) for key in ("GH_TOKEN", "GITHUB_TOKEN",
                 "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN", "GITHUB_ACTIONS", "CI")),
                "OWNER_AUTH_CONTEXT_REQUIRED")
        home = Path.home().resolve()
        install = home / ".local" / "lib" / "dev-workflow-p12"
        require(Path(__file__).resolve() == install / "tools" / "projectctl.py",
                "REVIEWED_OWNER_INSTALL_REQUIRED")
        # Refuse a group/world-accessible install root. This is a guard
        # against an accidental shared checkout, not protection against root
        # or agents sharing this owner OS identity.
        private_home_directory(install)
        directory = home / ".local" / "state" / "dev-workflow-p12"
        private_home_directory(directory)
        store = StateStore(directory)
        if args.action == "status":
            # No gh calls for local hold inspection.
            result = Controller(None, store).run("status")
        else:
            config_dir = home / ".config" / "dev-workflow-p12-gh"
            private_home_directory(config_dir)
            executable = next((p for p in (Path("/usr/bin/gh"), Path("/usr/local/bin/gh"))
                               if p.is_file() and os.access(p, os.X_OK)), None)
            require(executable is not None, "GH_REQUIRED")
            try:
                from .project_result_client import ResultClient
            except ImportError:
                from project_result_client import ResultClient
            controller = Controller(Gateway(Gh(executable, directory, config_dir, home=home)), store,
                                    result_client=ResultClient.configured(install,home))
            result = controller.run(args.action)
        print(result)
        if result == "CANCELLED":
            print("取消しました。次の操作：必要なら再起動し、現在の状態を確認してください。")
        elif result == "NO_CANDIDATE":
            print("次の操作：新しい要求が必要なときに起動してください。")
        elif result == "INITIALIZED":
            print("次の操作：通常起動時に候補を確認してください。")
        elif result == "RESOLVED":
            print("本人処置の記録を完了。個別処理の成功を意味しません。")
        return 0
    except Stop as exc:
        print("停止: " + diag.describe(str(exc)), file=sys.stderr)
        return 1
    except (Exception, KeyboardInterrupt):
        print("停止: " + diag.describe("UNKNOWN_RECHECK"), file=sys.stderr)
        return 1


def main(argv=None, *, entrypoint=run_entrypoint, ask_close=input):
    parser = argparse.ArgumentParser(description="本人専用 P12 個別承認（作業再開はレビュー合格ではない）")
    parser.add_argument("--hold-on-exit", action="store_true",
                        help="本人ショートカット用：終了結果をEnterまで表示")
    parser.add_argument("action", nargs="?", default="menu",
                        choices=("menu", "initialize", "status", "approve", "resolve", "result", "wait",
                                 "control-accept", "control-recover", "control-drained"))
    args = parser.parse_args(argv)
    result = entrypoint(args)
    # Only the reviewed shortcut passes this flag. No waiting in the direct
    # CLI or non-interactive environments. Preserve success/failure exit code.
    if args.hold_on_exit and sys.stdin.isatty() and sys.stdout.isatty():
        try:
            ask_close("Enterキーで閉じる：")
        except (EOFError, KeyboardInterrupt):
            pass
    return result


if __name__ == "__main__":
    raise SystemExit(main())
