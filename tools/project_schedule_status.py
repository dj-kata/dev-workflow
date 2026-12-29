"""公開Actionsの稼働状況だけを観測する本人用CLI（P17 C-PR1）。"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from http.client import HTTPException
import json
import re
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlsplit
from urllib.request import (
    HTTPRedirectHandler, ProxyHandler, Request, build_opener, getproxies,
)

UTC = timezone.utc
JST = timezone(timedelta(hours=9))
HOST = "api.github.com"
PREFIX = "/repos/dj-kata/dev-workflow"
REPO_ALIAS = "/repositories/1513457188"
BASE = "https://" + HOST
WINDOW_DAYS = 30
QUICK_ROWS = 20
DETAIL_ROWS = 100
DETAIL_PAGE_CAP = 12  # workflowごと。再確認GETも含むAPI上限は別
QUICK_CALLS = 13
DETAIL_CALLS = 25
DETAIL_SEARCH_CALLS = 17  # 残り8GET以上を詳細履歴・jobに確保
SUCCESS_HINT_ROUNDS = 2  # 各履歴のrun成功候補を最大2件優先
QUICK_SECONDS = 180
DETAIL_SECONDS = 300
REQUEST_TIMEOUT = 15
RESPONSE_CAP = 8 * 1024 * 1024
RUN_STATUSES = {
    "completed", "queued", "in_progress", "waiting", "requested", "pending",
}
CONCLUSIONS = {
    "success", "failure", "skipped", "cancelled", "timed_out", "neutral",
    "action_required", "stale", "startup_failure",
}
WORKFLOW_STATES = {
    "active", "disabled_manually", "disabled_inactivity", "disabled_fork", "deleted",
}
DISABLED = WORKFLOW_STATES - {"active"}
EVENTS = {"schedule", "issue_comment", "workflow_dispatch"}


# BEGIN GENERATED P19 API BUDGET
RATE_FRESH_SECONDS = 300
RATE_MARGIN = 5
RATE_CLOCK_TOLERANCE = 5
RATE_UNKNOWN_PAUSE = 60
RATE_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=timezone.utc)


@dataclass(frozen=True)
class RateInfo:
    limit: int | None = None
    remaining: int | None = None
    reset: datetime | None = None
    retry_at: datetime | None = None
    kind: str = "unknown"
    resource: str | None = None
    observed_at: datetime | None = None
    observed_mono: float | None = None
    valid: bool = False
    diagnostic: str = "QUOTA_UNKNOWN"
    # UTC deadlines are retained privately for stopping even when JST cannot
    # represent them. The display fields above contain only safe instants.
    reset_fence: datetime | None = None
    retry_fence: datetime | None = None


def safe_budget_time(value):
    """Return UTC only if both UTC and JST can represent the instant."""
    if not isinstance(value, type(RATE_EPOCH_UTC)) or value.tzinfo is None:
        return None
    try:
        if value.utcoffset() is None:
            return None
        utc = value.astimezone(timezone.utc)
        utc.astimezone(timezone(timedelta(hours=9)))
        return utc
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def header_value(headers, name):
    if headers is None:
        return None
    try:
        values = headers.get_all(name) if hasattr(headers, "get_all") else [
            v for k, v in headers.items() if isinstance(k, str) and k.lower() == name.lower()]
        value = values[0] if values and len(values) == 1 else None
        return value if isinstance(value, str) and len(value) <= 128 else None
    except (AttributeError, ValueError, TypeError):
        return None


def header_present(headers, name):
    try:
        return any(isinstance(k, str) and k.lower() == name.lower() for k in headers.keys())
    except (AttributeError, ValueError, TypeError):
        return False


def header_int(raw):
    return int(raw) if isinstance(raw, str) and re.fullmatch(r"[0-9]{1,12}", raw) else None


def rate_info(headers, now, status=None, observed_mono=None):
    limit = header_int(header_value(headers, "X-RateLimit-Limit"))
    remaining = header_int(header_value(headers, "X-RateLimit-Remaining"))
    inconsistent = limit is not None and remaining is not None and remaining > limit
    if inconsistent:
        remaining = None
    reset_fence = retry_fence = None
    epoch = header_int(header_value(headers, "X-RateLimit-Reset"))
    if epoch is not None:
        try:
            # Arithmetic in the UTC datetime domain avoids platform-specific
            # gmtime/fromtimestamp limits (notably on Windows).
            reset_fence = RATE_EPOCH_UTC + timedelta(seconds=epoch)
        except (OverflowError, OSError, ValueError):
            pass
    retry = header_value(headers, "Retry-After")
    seconds = header_int(retry)
    try:
        if seconds is not None:
            retry_fence = now.astimezone(timezone.utc) + timedelta(seconds=seconds)
        elif retry is not None:
            parsed = parsedate_to_datetime(retry)
            if parsed.tzinfo is not None:
                retry_fence = parsed.astimezone(timezone.utc)
    except (ValueError, TypeError, OverflowError, OSError):
        pass
    # UTC validity is not sufficient for display in a positive offset zone.
    # A valid UTC-only stop deadline must not be discarded/shortened.
    reset = safe_budget_time(reset_fence)
    retry_at = safe_budget_time(retry_fence)
    raw_resource = header_value(headers, "X-RateLimit-Resource")
    resource = raw_resource if raw_resource in ("core", "search", "graphql", "code_search", "integration_manifest", "dependency_snapshots", "code_scanning_upload", "scim", "actions_runner_registration", "source_import") else None
    retry_present = header_present(headers, "Retry-After")
    # Error/zero fences remain conservative even with incomplete quota headers.
    kind = ("primary" if remaining == 0 else
            "secondary_possible" if status in (403, 429) and retry_fence is not None and remaining is not None and remaining > 0 else
            "limited_unknown" if status == 429 or status == 403 and retry_present else
            "unknown")
    fields = (("X-RateLimit-Limit", limit), ("X-RateLimit-Remaining", remaining),
              ("X-RateLimit-Reset", reset), ("X-RateLimit-Resource", resource), ("Retry-After", retry_at))
    malformed = inconsistent or limit == 0 or any(header_present(headers, key) and value is None for key, value in fields)
    valid = (not malformed and resource == "core" and limit is not None and limit > 0 and
             remaining is not None and reset is not None and reset > now)
    diagnostic = ("QUOTA_HEADER_INVALID" if malformed else "QUOTA_STALE" if reset is not None and reset <= now else
                  "QUOTA_OBSERVED" if valid else "QUOTA_UNKNOWN")
    return RateInfo(limit, remaining, reset, retry_at, kind, resource, now, observed_mono,
                    valid, diagnostic, reset_fence, retry_fence)


class ApiBudget:
    """Session-local advisory quota, with monotonic conservative server fences.

    A balance is never a reservation. No extra endpoint, sleeps, automatic
    retries, or authentication mode changes are performed by this class.
    """
    def __init__(self, *, now, monotonic):
        self.now, self.monotonic = now, monotonic
        self.rate = RateInfo()
        self.previous = None
        self.last_valid = None
        self.sample = None
        self.fence_until = None
        self.clock_invalid = False
        self.clock_generation = 0

    def _clock(self):
        wall, mono = self.now(), self.monotonic()
        if self.sample is not None:
            old_wall, old_mono = self.sample
            drift = (wall-old_wall).total_seconds() - (mono-old_mono)
            if mono < old_mono or wall < old_wall or abs(drift) > RATE_CLOCK_TOLERANCE:
                self.clock_invalid = True
                self.clock_generation += 1
                # A broken monotonic clock cannot prove that a fence elapsed.
                if mono < old_mono and self.fence_until is not None:
                    self.fence_until = mono + max(0, self.fence_until-old_mono)
        self.sample = wall, mono
        return wall, mono

    def observe(self, headers, status=None):
        prior_generation = self.clock_generation
        wall, mono = self._clock()
        self.previous = self.last_valid
        self.rate = rate_info(headers, wall, status, mono)
        if self.rate.valid and not self.clock_invalid:
            self.last_valid = self.rate
        # Recovery requires a new normal trustworthy header after a clock
        # discontinuity, not an apparent local reset time alone.
        if (self.clock_invalid and self.clock_generation == prior_generation and self.rate.valid
                and self.rate.kind == "unknown" and not self._active_fence(mono)):
            self.clock_invalid = False
            self.last_valid = self.rate
        r = self.rate
        server_stop = r.kind != "unknown" or (status is not None and status >= 400 and r.retry_fence is not None)
        if server_stop:
            seconds = [max(0, (gate-wall).total_seconds()) for gate in (
                r.reset_fence if r.remaining == 0 else None, r.retry_fence) if gate is not None]
            if not seconds or max(seconds) <= 0:
                seconds.append(RATE_UNKNOWN_PAUSE)
            self.fence_until = max([mono + max(seconds)] + ([self.fence_until] if self.fence_until is not None else []))
        return self.rate

    def _active_fence(self, mono):
        return self.fence_until is not None and mono < self.fence_until

    def blocked(self):
        if self.fence_until is None:
            return False
        _, mono = self._clock()
        return self._active_fence(mono)

    def _freshness(self):
        r = self.rate
        if r.observed_mono is None:
            return "QUOTA_UNKNOWN", None, "no_observation"
        now, mono = self._clock()
        age = max(0, mono-r.observed_mono)
        if (self.clock_invalid or r.observed_at is not None and
                abs((now-r.observed_at).total_seconds()-age) > RATE_CLOCK_TOLERANCE):
            return "QUOTA_CLOCK_RECHECK", age, "clock_changed"
        if r.diagnostic == "QUOTA_HEADER_INVALID":
            return r.diagnostic, age, "header_invalid"
        if r.reset is not None and r.reset <= now:
            return "QUOTA_STALE", age, "reset_elapsed"
        if age > RATE_FRESH_SECONDS:
            return "QUOTA_STALE", age, "age_expired"
        reason = ("observed" if r.diagnostic == "QUOTA_OBSERVED" else
                  "resource_mismatch" if r.resource is not None and r.resource != "core" else
                  "header_incomplete")
        return r.diagnostic, age, reason

    def recent_remaining(self):
        diagnostic, _, _ = self._freshness()
        return self.rate.remaining if diagnostic == "QUOTA_OBSERVED" else None

    def estimate(self, required):
        if required == 0:
            return "ok"
        if self.blocked():
            return "blocked"
        remaining = self.recent_remaining()
        if remaining is None:
            return "unknown"
        if remaining < required:
            return "short"
        if remaining < required + RATE_MARGIN:
            return "low"
        return "ok"

    def report(self):
        diagnostic, age, reason = self._freshness()
        def encode(r):
            if r is None:
                return None
            def stamp(dt):
                safe = safe_budget_time(dt)
                return safe.isoformat().replace("+00:00", "Z") if safe is not None else None
            malformed = r.diagnostic == "QUOTA_HEADER_INVALID"
            return {"mode": "anonymous", "resource": r.resource,
                    "limit": None if malformed else r.limit,
                    "remaining": None if malformed else r.remaining,
                    "reset": stamp(r.reset), "retry_at": stamp(r.retry_at),
                    "kind": r.kind, "observed_at": stamp(r.observed_at), "valid": r.valid,
                    "diagnostic": r.diagnostic}
        return {"latest": encode(self.rate), "previous": encode(self.previous),
                "diagnostic": diagnostic, "reason": reason, "age_seconds": int(age) if age is not None else None,
                "recent_remaining": self.rate.remaining if diagnostic == "QUOTA_OBSERVED" else None,
                "server_fence": self.blocked()}
# END GENERATED P19 API BUDGET


@dataclass(frozen=True)
class Target:
    name: str
    workflow_id: int
    path: str
    job: str
    thresholds: tuple[int, int, int]


TARGETS = (
    Target("要求受付", 470595085, ".github/workflows/project-requests.yml",
           "process", (1, 6, 18)),
    Target("整合性巡回", 470555616, ".github/workflows/project-reconcile.yml",
           "reconcile", (3, 12, 24)),
)


class ObservationError(Exception):
    """外部データ・例外本文を表示しないための固定分類。"""
    def __init__(self, code):
        super().__init__(code)
        self.code = code


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def public_opener():
    # 通常の公開ネットワーク経路としてOS/proxy設定のみ利用する。
    # ユーザー情報付きproxyは利用せず、GitHub/gh/PAT等のcredentialは取得しない。
    proxies = {}
    for key, url in getproxies().items():
        if key not in {"http", "https"}:
            continue
        try:
            p = urlsplit(url)
            if (p.scheme in {"http", "https"} and p.hostname
                    and p.username is None and p.password is None
                    and not p.query and not p.fragment):
                proxies[key] = url
        except (ValueError, TypeError):
            pass
    return build_opener(ProxyHandler(proxies), NoRedirect())


def strict_json(raw):
    def unique(pairs):
        result = {}
        for k, v in pairs:
            if k in result:
                raise ObservationError("invalid_json")
            result[k] = v
        return result

    def bad_constant(_):
        raise ObservationError("invalid_json")

    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=unique,
                           parse_constant=bad_constant)
    except (UnicodeError, ValueError, RecursionError):
        raise ObservationError("invalid_json") from None
    if not isinstance(value, dict):
        raise ObservationError("invalid_json")
    return value


def positive(value):
    return type(value) is int and 0 < value <= 2**63 - 1


def timestamp(value):
    if not isinstance(value, str) or not re.fullmatch(
            r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z", value):
        raise ObservationError("invalid_time")
    try:
        return datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError:
        raise ObservationError("invalid_time") from None


def utc_text(value):
    return value.isoformat().replace("+00:00", "Z") if value else None


def cutoff_text(value):
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def known(value, allowed):
    if not isinstance(value, str) or value not in allowed:
        return "unknown"
    return value


def status_of(status, conclusion):
    status = known(status, RUN_STATUSES)
    return known(conclusion, CONCLUSIONS) if status == "completed" else status


def retry_after(headers, now):
    # Legacy public helper; the canonical strict parser validates duplicate,
    # invalid or overflowing headers. Do not display input text.
    observed = rate_info(headers, now)
    if observed.retry_at is None:
        return None
    return max(0, int((observed.retry_at - now).total_seconds()))

def workflow_path(target):
    return f"{PREFIX}/actions/workflows/{target.workflow_id}"


class PublicAPI:
    """固定公開repoのみ・GET専用。redirect、認証、再試行は使わない。"""
    def __init__(self, *, detail=False, opener=None, clock=time.monotonic,
                 utcnow=lambda: datetime.now(UTC), progress=None):
        self.opener = opener if opener is not None else public_opener()
        self.clock = clock
        self.utcnow = utcnow
        self.per_target = DETAIL_CALLS if detail else QUICK_CALLS
        self.time_limit = DETAIL_SECONDS if detail else QUICK_SECONDS
        self.started = clock()
        self.deadline = self.started + self.time_limit
        self.budget = ApiBudget(now=utcnow, monotonic=clock)
        self.progress = progress
        self.last_progress = None
        self.response_bytes = 0
        self.calls = {target.workflow_id: 0 for target in TARGETS}
        self.halted = False
        self.retry_after_seconds = None

    def budget_report(self):
        # 表示用の予算情報は成功・最新性の判定に使用しない。
        remaining = self.budget.recent_remaining()
        rate = self.budget.rate
        return dict(
            attempts=sum(self.calls.values()),
            limit_per_target=self.per_target,
            limit_total=self.per_target * len(TARGETS),
            elapsed_seconds=max(0, int(self.clock() - self.started)),
            time_limit_seconds=self.time_limit,
            response_bytes=self.response_bytes,
            remaining=remaining,
            limit=rate.limit if remaining is not None else None,
            minimum_next_get=1,
            reset_utc=utc_text(rate.reset) if remaining is not None else None,
            warning=("unknown" if remaining is None else
                     "low" if remaining <= RATE_MARGIN else None),
        )

    def notify_progress(self, target=None, *, complete=False):
        if self.progress is None:
            return
        now = self.clock()
        if (not complete and self.last_progress is not None
                and now - self.last_progress < 5):
            return
        self.last_progress = now
        budget = self.budget_report()
        left = budget["remaining"]
        label = "不明" if left is None else str(left)
        phase = "観測終了" if complete else f"{target.name} 観測中"
        self.progress(
            f"{phase}: GET {budget['attempts']}/{budget['limit_total']} "
            f"（{budget['elapsed_seconds']}秒、直近残量 {label}）")

    def get(self, target, path, params=()):
        wp = workflow_path(target)
        if target not in TARGETS or (
                path not in {wp, wp + "/runs"}
                and not re.fullmatch(
                    re.escape(PREFIX) + r"/actions/runs/[1-9][0-9]{0,18}/"
                    r"attempts/[1-9][0-9]{0,18}/jobs", path)):
            raise ObservationError("invalid_endpoint")
        if self.halted or self.budget.blocked():
            raise ObservationError("rate_limit")
        # 残りの全件数は一覧によって変わるため、現在必須の次のGET
        # を最小見積りとする。最大数を予約できないだけでは止めない。
        if self.budget.estimate(1) == "short":
            raise ObservationError("rate_limit")
        if self.calls[target.workflow_id] >= self.per_target:
            raise ObservationError("call_limit")
        remaining = self.deadline - self.clock()
        if remaining <= 0:
            raise ObservationError("time_limit")
        self.calls[target.workflow_id] += 1
        self.notify_progress(target)
        url = BASE + path + ("?" + urlencode(params) if params else "")
        req = Request(url, method="GET", headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "dev-workflow-public-schedule-status/1",
            "X-GitHub-Api-Version": "2022-11-28",
        })
        headers_seen = False
        try:
            with self.opener.open(req, timeout=min(REQUEST_TIMEOUT, remaining)) as response:
                if response.geturl() != url or response.status != 200:
                    raise ObservationError("redirect_or_status")
                self.budget.observe(response.headers, status=response.status)
                headers_seen = True
                if self.budget.blocked() or header_value(response.headers, "X-RateLimit-Remaining") == "0":
                    self.halted = True
                raw = response.read(RESPONSE_CAP + 1)
                self.response_bytes += len(raw)
                if len(raw) > RESPONSE_CAP:
                    raise ObservationError("response_limit")
                result = strict_json(raw)
                link = (response.headers or {}).get("Link", "")
                if self.clock() >= self.deadline:
                    raise ObservationError("time_limit")
                return result, link
        except HTTPError as e:
            # bodyは読まず、機密情報や任意URLが例外本文に残らないようにする。
            try:
                rate = self.budget.observe(e.headers, status=e.code)
                headers_seen = True
                wait = (max(0, int((rate.retry_at - rate.observed_at).total_seconds()))
                        if rate.retry_at is not None else None)
                if rate.retry_fence is not None:
                    # UTCで有効ならJST表示不能でも停止する。
                    self.retry_after_seconds = wait
                    self.halted = True
                limited = e.code == 429 or (
                    e.code == 403 and (
                        header_value(e.headers, "X-RateLimit-Remaining") == "0" or rate.retry_fence is not None))
                if self.budget.blocked():
                    self.halted = True
                if limited:
                    self.halted = True
                    raise ObservationError("rate_limit") from None
                if 300 <= e.code < 400:
                    raise ObservationError("redirect_or_status") from None
                code = {401: "http_401", 403: "http_403", 404: "http_404"}.get(
                    e.code, "server_error" if 500 <= e.code < 600 else "http_error")
                raise ObservationError(code) from None
            finally:
                e.close()
        except TimeoutError:
            raise ObservationError("timeout") from None
        except URLError as e:
            raise ObservationError("timeout" if isinstance(e.reason, TimeoutError)
                                   else "network_error") from None
        except (OSError, HTTPException):
            raise ObservationError("network_error") from None
        finally:
            if not headers_seen:
                self.budget.observe(None)


def has_next(link, path, params, page):
    """Linkを辿らず、固定URLの次ページだけを生成する。

    GitHubの同一repo数値ID形式も検証可能な既知aliasとして受理。
    他ホスト/port/fragment/userinfo/query変更/重複nextは拒否する。
    """
    if not link:
        return False
    if len(link) > 16000:
        raise ObservationError("invalid_pagination")
    next_urls = []
    for part in link.split(","):
        match = re.fullmatch(r'\s*<([^<>]+)>\s*;\s*rel="(next|prev|first|last)"\s*', part)
        if not match:
            raise ObservationError("invalid_pagination")
        if match.group(2) == "next":
            next_urls.append(match.group(1))
    if not next_urls:
        return False
    if len(next_urls) != 1:
        raise ObservationError("invalid_pagination")
    try:
        p = urlsplit(next_urls[0])
        expected = dict(params)
        expected["page"] = str(page + 1)
        query = parse_qsl(p.query, keep_blank_values=True, strict_parsing=True,
                          max_num_fields=20)
        alias = REPO_ALIAS + path[len(PREFIX):]
        if (p.scheme != "https" or p.netloc != HOST or p.fragment
                or p.path not in {path, alias}
                or len(query) != len(expected) or dict(query) != expected):
            raise ObservationError("invalid_pagination")
    except ValueError:
        raise ObservationError("invalid_pagination") from None
    return True


@dataclass(frozen=True)
class Run:
    id: int
    attempt: int
    event: str
    created: datetime
    status: str
    conclusion: str

    @property
    def key(self):
        return self.created, self.id

    @property
    def display_state(self):
        return self.conclusion if self.status == "completed" else self.status

    def info(self):
        return dict(run_id=self.id, run_attempt=self.attempt, event=self.event,
                    created_at=utc_text(self.created), status=self.status,
                    conclusion=self.conclusion)


@dataclass(frozen=True)
class Job:
    state: str
    completed: datetime | None = None
    detail: str | None = None

    def info(self):
        return dict(state=self.state, completed_at=utc_text(self.completed),
                    detail=self.detail)


@dataclass
class History:
    runs: list[Run] = field(default_factory=list)
    complete: bool = False
    errors: list[str] = field(default_factory=list)


def run_from(raw, target, start, end, schedule_only):
    if (not isinstance(raw, dict) or raw.get("workflow_id") != target.workflow_id
            or raw.get("head_branch") != "main" or raw.get("path") != target.path
            or not positive(raw.get("id")) or not positive(raw.get("run_attempt"))):
        raise ObservationError("run_identity")
    created = timestamp(raw.get("created_at"))
    if not start <= created <= end:
        raise ObservationError("history_changed")
    event = known(raw.get("event"), EVENTS)
    if schedule_only and event != "schedule":
        raise ObservationError("run_identity")
    return Run(raw["id"], raw["run_attempt"], event, created,
               known(raw.get("status"), RUN_STATUSES),
               known(raw.get("conclusion"), CONCLUSIONS))


def list_page(api, target, start, end, schedule_only, page, size):
    params = {
        "branch": "main",
        "created": f"{cutoff_text(start)}..{cutoff_text(end)}",
        "per_page": str(size),
        "page": str(page),
    }
    if schedule_only:
        params["event"] = "schedule"
    path = workflow_path(target) + "/runs"
    raw, link = api.get(target, path, params)
    count = raw.get("total_count")
    rows = raw.get("workflow_runs")
    if (type(count) is not int or not 0 <= count <= 2**63 - 1
            or not isinstance(rows, list) or len(rows) > size or len(rows) > count):
        raise ObservationError("invalid_response")
    runs = [run_from(row, target, start, end, schedule_only) for row in rows]
    if len({r.id for r in runs}) != len(runs):
        raise ObservationError("history_changed")
    # GitHubの作成日時降順。秒内同時runはIDで安定順を作る。
    if any(a.created < b.created for a, b in zip(runs, runs[1:])):
        raise ObservationError("history_changed")
    next_page = has_next(link, path, params, page)
    return runs, count, next_page


def run_state_unknown(run):
    return (run.event == "unknown" or run.status == "unknown"
            or run.status == "completed" and run.conclusion == "unknown")


def cross_history_changed(sched, anywake, *, schedule_start=None):
    """同じcutoff内で双方の共通範囲に入るschedule runを双方向照合。

    schedule_startで短い詳細期間を指定できる。共通IDの属性矛盾は
    期間外でも検出し、未知IDの欠落だけを証明可能な期間に制限する。
    作成時刻が同じ境界runはAPIの秒内順序不明のため、片側が完全
    でない限り欠落と断定しない。
    """
    def missing(run, history, by_id, start=None):
        if run.id in by_id:
            return by_id[run.id] != run
        if start is not None and run.created < start:
            return False
        return (history.complete or
                bool(history.runs and run.created > history.runs[-1].created))

    all_by_id = {run.id: run for run in anywake.runs}
    schedule_by_id = {run.id: run for run in sched.runs}
    return (any(missing(run, anywake, all_by_id) for run in sched.runs)
            or any(missing(run, sched, schedule_by_id, schedule_start)
                   for run in anywake.runs if run.event == "schedule"))


def quick_history(api, target, start, end, schedule_only):
    result = History()
    try:
        runs, count, more = list_page(
            api, target, start, end, schedule_only, 1, QUICK_ROWS)
        result.runs = sorted(runs, key=lambda r: r.key, reverse=True)
        result.complete = not more and count == len(runs)
        if any(run_state_unknown(r) for r in runs):
            result.errors.append("run_state_unknown")
        if (more and count <= len(runs)) or (not more and count != len(runs)):
            result.errors.append("history_incomplete")
    except ObservationError as e:
        result.errors.append(e.code)
    return result


def windows(start, end):
    # 秒精度の非重複UTC日次窓。最新側から取得。
    while end >= start:
        midnight = end.replace(hour=0, minute=0, second=0, microsecond=0)
        first = max(start, midnight)
        yield first, end
        end = first - timedelta(seconds=1)


def detailed_history(api, target, start, end):
    result = History()
    pages = 0
    seen = {}
    try:
        for lo, hi in windows(start, end):
            page = 1
            first = None
            last = None
            window_count = None
            window_rows = 0
            while True:
                if pages >= DETAIL_PAGE_CAP:
                    raise ObservationError("page_limit")
                pages += 1
                rows, count, more = list_page(
                    api, target, lo, hi, True, page, DETAIL_ROWS)
                if page == 1:
                    first = (rows, count, more)
                    window_count = count
                    if count > 1000:
                        raise ObservationError("search_limit")
                elif count != window_count:
                    raise ObservationError("history_changed")
                if last is not None and rows and last < rows[0].created:
                    raise ObservationError("history_changed")
                if rows:
                    last = rows[-1].created
                for run in rows:
                    if run.id in seen:
                        raise ObservationError("history_changed")
                    seen[run.id] = run
                window_rows += len(rows)
                if not more:
                    if window_rows != window_count:
                        raise ObservationError("history_incomplete")
                    break
                if not rows or window_rows >= window_count:
                    raise ObservationError("history_changed")
                page += 1
            if page > 1:
                # ページ移動・最新attempt/status等の変化を部分的に検知。
                # APIに原子的snapshotはなく、同時削除/追加を完全には検出しない。
                if pages >= DETAIL_PAGE_CAP:
                    raise ObservationError("page_limit")
                pages += 1
                if list_page(api, target, lo, hi, True, 1, DETAIL_ROWS) != first:
                    raise ObservationError("history_changed")
        result.complete = True
    except ObservationError as e:
        result.errors.append(e.code)
    result.runs = sorted(seen.values(), key=lambda r: r.key, reverse=True)
    if any(run_state_unknown(r) for r in result.runs):
        result.errors.append("run_state_unknown")
    return result


def target_job(api, target, run):
    path = f"{PREFIX}/actions/runs/{run.id}/attempts/{run.attempt}/jobs"
    raw, link = api.get(target, path, {"per_page": "100"})
    jobs = raw.get("jobs")
    total = raw.get("total_count")
    if (type(total) is not int or not 0 <= total <= 100 or not isinstance(jobs, list)
            or len(jobs) != total or link):
        raise ObservationError("jobs_incomplete")
    rows = [j for j in jobs if isinstance(j, dict) and j.get("name") == target.job]
    if any(not isinstance(j, dict) for j in jobs):
        raise ObservationError("invalid_response")
    if len(rows) != 1:
        raise ObservationError("target_job_unconfirmed")
    job = rows[0]
    if (not positive(job.get("run_id")) or not positive(job.get("run_attempt"))
            or job.get("run_id") != run.id or job.get("run_attempt") != run.attempt
            or not positive(job.get("id")) or job.get("head_branch") != "main"):
        raise ObservationError("job_identity")
    state = status_of(job.get("status"), job.get("conclusion"))
    if state == "success":
        started, completed = timestamp(job.get("started_at")), timestamp(job.get("completed_at"))
        if not run.created <= started <= completed <= api.utcnow():
            raise ObservationError("invalid_time")
        return Job(state, completed)
    if state == "unknown":
        raise ObservationError("target_job_unconfirmed")
    return Job(state)


def workflow_meta(api, target, as_of):
    raw, link = api.get(target, workflow_path(target))
    if (link or raw.get("id") != target.workflow_id or raw.get("path") != target.path):
        raise ObservationError("workflow_identity")
    state = known(raw.get("state"), WORKFLOW_STATES)
    if state == "unknown":
        raise ObservationError("workflow_state_unknown")
    created = timestamp(raw.get("created_at"))
    if created > as_of:
        raise ObservationError("invalid_time")
    return state, created


def gap_state(workflow_state, history, now, target):
    if workflow_state in DISABLED:
        return "workflow_disabled", None
    if history.errors and not history.runs:
        return "unknown", None
    if not history.runs:
        return "not_observed", None
    seconds = max(0, int((now - history.runs[0].created).total_seconds()))
    levels = ("normal", "caution", "long_gap", "urgent_check")
    n = sum(seconds >= hours * 3600 for hours in target.thresholds)
    if history.errors or workflow_state == "unknown":
        return "unknown", seconds
    return levels[n], seconds


def observe_target(api, target, as_of, detail_days):
    start = as_of - timedelta(days=WINDOW_DAYS)
    state = "unknown"
    errors = []
    try:
        state, _ = workflow_meta(api, target, as_of)
    except ObservationError as e:
        errors.append(e.code)
    sched = quick_history(api, target, start, as_of, True)
    anywake = quick_history(api, target, start, as_of, False)
    errors.extend(sched.errors + anywake.errors)
    cache = {}
    search_end = min(api.per_target,
                     DETAIL_SEARCH_CALLS if detail_days is not None else QUICK_CALLS)

    def read_job(run, quick=False):
        if run is None:
            return None
        key = (run.id, run.attempt)
        if key not in cache:
            if quick and api.calls[target.workflow_id] >= search_end:
                return Job("unknown", detail="call_limit")
            try:
                cache[key] = target_job(api, target, run)
            except ObservationError as e:
                cache[key] = Job("unknown", detail=e.code)
                # 実際に観測した失敗は候補の再選択で消さない。
                errors.append(e.code)
        return cache[key]

    # 最新runのjob状態を優先。二経路間で同じrun/attemptのjob GETを共有。
    latest_sched = sched.runs[0] if sched.runs else None
    latest_any = anywake.runs[0] if anywake.runs else None
    latest_sched_job = read_job(latest_sched, quick=True)
    latest_any_job = read_job(latest_any, quick=True)

    histories = (sched, anywake)

    def cached_job(run):
        return cache.get((run.id, run.attempt))

    def selected_success(history):
        # 選択・探索範囲・未確認判定に同じ候補を使う。完了時刻が
        # 逆転しても、確認済み対象jobの最新完了時刻を優先する。
        successful = [(run, cached_job(run)) for run in history.runs
                      if cached_job(run) is not None and cached_job(run).state == "success"]
        return max(successful, key=lambda pair: (pair[1].completed, pair[0].key),
                   default=None)

    def created_second(run):
        return run.created.replace(microsecond=0)

    def required_prefix(history, selected):
        # 表示候補より新しいrunをすべて確認する。同じ作成秒は
        # APIの並び順に頼らず同じ範囲として扱う。
        if selected is None:
            return history.runs
        boundary = created_second(selected[0])
        return [run for run in history.runs if created_second(run) >= boundary]

    def next_candidate(history, *, prefer_success):
        # runの結論は順序付けにだけ使用する。SKIP・failure・cancelled
        # その他のrunを対象job成功の探索から除外しない。
        for run in required_prefix(history, selected_success(history)):
            if cached_job(run) is not None:
                continue
            if not prefer_success or (run.status == "completed" and run.conclusion == "success"):
                return run
        return None

    # 最新jobを確認した後、古い連続SKIPで予算を使い切る前に、
    # 両履歴の有望候補を交互に少数照会する。候補が成功しなければ
    # 後続候補も試すが、候補探索だけで予算を消費しない。
    for _ in range(SUCCESS_HINT_ROUNDS):
        for history in histories:
            candidate = next_candidate(history, prefer_success=True)
            if candidate is not None:
                read_job(candidate, quick=True)

    def fill_prefix():
        # 最新完了候補が再選択されるたび、確認すべき作成時刻範囲も
        # 再計算する。両履歴で共有したcacheの結果を使い、上限を守る。
        while api.calls[target.workflow_id] < search_end:
            progressed = False
            for history in histories:
                candidate = next_candidate(history, prefer_success=False)
                if candidate is not None:
                    read_job(candidate, quick=True)
                    progressed |= cached_job(candidate) is not None
            if not progressed:
                break

    fill_prefix()

    def probe_uncertainty(history, selected):
        required = required_prefix(history, selected)
        missing = any(cached_job(run) is None for run in required)
        unknown = any(cached_job(run) is not None and cached_job(run).state == "unknown"
                      for run in required)
        # 不完全一覧の最古境界と候補が同秒なら未取得の同秒runが
        # 存在し得る。古いrunの遅延完了は網羅性で別途表す。
        range_unconfirmed = not history.complete and (
            selected is None or created_second(history.runs[-1]) == created_second(selected[0]))
        return bool(history.errors) or missing or unknown or range_unconfirmed

    def missing_at_limit(history):
        return api.calls[target.workflow_id] >= search_end and any(
            cached_job(run) is None for run in required_prefix(history, selected_success(history)))

    def observed_success(history):
        selected = selected_success(history)
        uncertain = probe_uncertainty(history, selected)
        exhaustive = history.complete and all(
            cached_job(run) is not None and cached_job(run).state != "unknown"
            for run in history.runs)
        if selected is not None:
            run, job = selected
            return dict(run=run.info(), job=job.info(), newer_unconfirmed=uncertain,
                        exhaustive=exhaustive)
        return dict(run=None, job=None, newer_unconfirmed=uncertain, exhaustive=exhaustive)

    schedule_success = observed_success(sched)
    any_success = observed_success(anywake)
    quick_limited = any(missing_at_limit(history) for history in histories)
    for job in (latest_sched_job, latest_any_job):
        if job is not None and job.detail:
            errors.append(job.detail)
    # 異なるリスト取得中のattempt/状態変化も隠さない。
    if cross_history_changed(sched, anywake):
        errors.append("history_changed")
    gap, seconds = gap_state(state, sched, as_of, target)
    result = dict(
        workflow_id=target.workflow_id, workflow_state=state,
        cutoff_utc=utc_text(as_of), quick_window_days=WINDOW_DAYS,
        quick_rows=QUICK_ROWS, schedule_run=latest_sched.info() if latest_sched else None,
        schedule_job=latest_sched_job.info() if latest_sched_job else None,
        any_run=latest_any.info() if latest_any else None,
        any_job=latest_any_job.info() if latest_any_job else None,
        schedule_success=schedule_success, any_success=any_success,
        schedule_history_complete=sched.complete,
        any_history_complete=anywake.complete,
        gap_state=gap, schedule_age_seconds=seconds,
    )
    if detail_days is not None:
        detail_start = as_of - timedelta(days=detail_days)
        # 簡易schedule一覧が固定cutoffの30日間全件なら、同一観測の
        # 部分期間をフィルタするだけでよい。再取得を省くため、その後の
        # 追加/変更は観測しない。対象jobは同じrun/attemptを個別確認。
        if "history_changed" in errors:
            # 同一cutoffの観測に矛盾があるとき、別の読み取りを追加して
            # 矛盾を隠さない。観測した部分件数のみを残す。
            detail = History([r for r in sched.runs if r.created >= detail_start],
                             False, ["history_changed"])
            detail_source = "partial_quick_snapshot"
        elif sched.complete and not sched.errors:
            detail = History([r for r in sched.runs if r.created >= detail_start], True)
            detail_source = "quick_snapshot"
        else:
            detail = detailed_history(api, target, detail_start, as_of)
            detail_source = "paged"
        errors.extend(detail.errors)
        # 短い詳細期間を両方の簡易履歴と照合する。詳細側だけに
        # 現れたrunも、簡易の観測済みprefix内なら矛盾。任意起動
        # 一覧だけで観測した同秒境界のrunも比較対象に含める。
        if (cross_history_changed(detail, sched, schedule_start=detail_start)
                or cross_history_changed(detail, anywake, schedule_start=detail_start)):
            errors.append("history_changed")
        if "history_changed" in errors:
            detail.complete = False
        counts = {}
        successes = 0
        unconfirmed = 0
        for run in detail.runs:
            code = run.display_state
            counts[code] = counts.get(code, 0) + 1
            job = read_job(run)
            successes += job.state == "success"
            if job.state == "unknown":
                unconfirmed += 1
                if job.detail:
                    errors.append(job.detail)
        intervals = [
            int((a.created - b.created).total_seconds())
            for a, b in zip(detail.runs, detail.runs[1:])
        ]
        result["statistics"] = dict(
            days=detail_days, start_utc=utc_text(detail_start), end_utc=utc_text(as_of),
            source=detail_source,
            observed_runs=len(detail.runs), run_states=counts,
            run_history_complete=detail.complete,
            target_job_success_observed=successes, target_job_unknown=unconfirmed,
            job_statistics_complete=detail.complete and unconfirmed == 0,
            max_observed_interval_seconds=max(intervals, default=None) if detail.complete else None,
        )
    if detail_days is not None and "history_changed" not in errors:
        # 矛盾のない詳細取得で同じ簡易run/attemptのjobが増えた場合、
        # 候補と未確認を再選択する。必要な追加照会は元の探索上限内
        # に限る。別履歴へ拡張せず、外部エラーは保持する。
        fill_prefix()
        schedule_success = observed_success(sched)
        any_success = observed_success(anywake)
        result.update(schedule_success=schedule_success, any_success=any_success)
        quick_limited = any(missing_at_limit(history) for history in histories)
    if quick_limited:
        errors.append("call_limit")
    # 詳細取得中の矛盾もすべての最終表示へ反映。別取得時点のrunを
    # 合成して候補を更新せず、既に観測したものは未確定の候補として残す。
    # workflowの公開状態自体は保持するが、観測間隔・最新性は不明。
    if "history_changed" in errors:
        result.update(gap_state="unknown", schedule_age_seconds=None,
                      schedule_history_complete=False, any_history_complete=False)
        for success in (schedule_success, any_success):
            success.update(newer_unconfirmed=True, exhaustive=False)
    result["api_calls"] = api.calls[target.workflow_id]
    result["diagnostics"] = sorted(set(errors))
    return result


def observe(*, days=None, api=None, now=None, progress=None):
    as_of = (now or datetime.now(UTC)).astimezone(UTC).replace(microsecond=0)
    api = api if api is not None else PublicAPI(detail=days is not None, progress=progress)
    targets = [observe_target(api, target, as_of, days) for target in TARGETS]
    api.notify_progress(complete=True)
    return dict(
        observed_at_utc=utc_text(as_of), repository="dj-kata/dev-workflow",
        branch="main", targets=targets, api_calls=sum(api.calls.values()),
        retry_after_seconds=api.retry_after_seconds,
        rate_observation=api.budget.report(),
        api_budget=api.budget_report(),
        result_scope="public_actions_only_not_individual_request_result",
        partial=any(t["diagnostics"] or
                    t["schedule_success"]["newer_unconfirmed"] or
                    t["any_success"]["newer_unconfirmed"] or
                    (days is not None and not t["statistics"]["job_statistics_complete"])
                    for t in targets),
    )


GAP_LABELS = {
    "unknown": "不明（観測不完全）", "normal": "観測間隔内",
    "caution": "注意", "long_gap": "長い空白", "urgent_check": "緊急確認",
    "not_observed": "未観測（停止とは断定しない）",
    "workflow_disabled": "workflow無効（公開状態）",
}
STATE_LABELS = {
    "success": "成功", "failure": "失敗", "skipped": "SKIP",
    "cancelled": "取消", "queued": "待機中", "waiting": "承認等待ち",
    "pending": "保留", "requested": "起動要求済み", "in_progress": "実行中",
    "timed_out": "時間切れ", "neutral": "中立", "action_required": "操作必要",
    "stale": "古い", "startup_failure": "起動失敗", "unknown": "未確認",
}
WORKFLOW_LABELS = {
    "active": "active（定期許可Variableは未確認）",
    "disabled_manually": "手動無効", "disabled_inactivity": "無活動による無効",
    "disabled_fork": "forkによる無効", "deleted": "削除済み", "unknown": "不明",
}
DIAGNOSTICS = {
    "rate_limit": "GitHub側レート制限等で停止（再試行なし）",
    "call_limit": "CLI内API呼出上限（GitHub側レート制限とは別）", "page_limit": "ページ取得上限",
    "time_limit": "観測の時間予算終了", "search_limit": "API検索結果上限",
    "http_401": "HTTP 401", "http_403": "HTTP 403", "http_404": "HTTP 404",
    "server_error": "HTTP 5xx", "http_error": "その他HTTPエラー",
    "timeout": "通信タイムアウト", "network_error": "ネットワークエラー",
    "invalid_json": "不正JSON", "invalid_time": "不正時刻",
    "invalid_response": "不正応答", "response_limit": "応答サイズ上限",
    "redirect_or_status": "redirect/予期しないHTTP状態を拒否",
    "invalid_pagination": "不正ページネーションを拒否",
    "invalid_endpoint": "許可外取得先を拒否", "workflow_identity": "workflow不一致",
    "workflow_state_unknown": "workflow状態不明",
    "run_identity": "run対象不一致", "job_identity": "job/attempt不一致",
    "run_state_unknown": "run状態または起動種別が未確認",
    "target_job_unconfirmed": "対象job未確認", "jobs_incomplete": "job一覧不完全",
    "history_changed": "取得中の履歴変化を検出",
    "history_incomplete": "履歴取得不完全",
}


def format_time(value):
    if value is None:
        return "未観測"
    try:
        dt = safe_budget_time(timestamp(value))
        if dt is not None:
            return f"{dt.astimezone(JST):%Y-%m-%d %H:%M:%S} JST / {dt:%Y-%m-%d %H:%M:%S} UTC"
    except (ObservationError, ValueError, TypeError, OverflowError, OSError):
        pass
    return "表示不能（不明）"


def duration(seconds):
    if seconds is None:
        return "不明"
    days, seconds = divmod(seconds, 86400)
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    return (f"{days}日" if days else "") + f"{hours}時間{minutes}分{seconds}秒"


def run_text(run, job, complete):
    if run is None:
        return "履歴なし（対象期間）" if complete else "未確認"
    state = run["conclusion"] if run["status"] == "completed" else run["status"]
    jobstate = STATE_LABELS.get(job["state"], "未確認") if job else "未確認"
    return (f"{format_time(run['created_at'])} / run {run['run_id']} "
            f"(attempt {run['run_attempt']}, {run['event']}) "
            f"run={STATE_LABELS.get(state, '不明')} / 対象job={jobstate}")


def success_text(success):
    run = success["run"]
    if not run:
        return "未確認" if success["newer_unconfirmed"] else "成功未観測（対象期間）"
    suffix = " ※より新しいrun等が未確認" if success["newer_unconfirmed"] else ""
    if not success["exhaustive"]:
        suffix += "（確認範囲内）"
    return (f"{format_time(success['job']['completed_at'])} / run {run['run_id']} "
            f"(attempt {run['run_attempt']}){suffix}")


def render(report):
    lines = ["GitHub Projects 自動化 稼働状況",
             f"観測基準: {format_time(report['observed_at_utc'])}",
             "公開Actionsの観測のみ。個別要求の成功・Project反映を保証しません。",
             f"簡易表示：過去{WINDOW_DAYS}日・作成順の最新{QUICK_ROWS}runずつ。"
             "処理成功は確認したjobのうち最新終了時刻（古いrunの遅延完了は網羅しない）。",
             "詳細表示にも通常表示相当を含みます。どちらの独立起動も毎回fresh取得です。"]
    for target, info in zip(TARGETS, report["targets"]):
        conflict = "history_changed" in info["diagnostics"]
        candidate = "（履歴不一致・観測候補のみ）" if conflict else ""
        lines.extend([
            f"\n【{target.name}】",
            f"workflow: {WORKFLOW_LABELS[info['workflow_state']]}",
            f"最終定期run生成{candidate}: {run_text(info['schedule_run'], info['schedule_job'], info['schedule_history_complete'])}",
            f"最終定期処理成功{candidate}: {success_text(info['schedule_success'])}",
            f"最新の任意起動run{candidate}: {run_text(info['any_run'], info['any_job'], info['any_history_complete'])}",
            f"最終正常処理（任意起動）{candidate}: {success_text(info['any_success'])}",
            f"定期run生成からの経過: {duration(info['schedule_age_seconds'])}",
            f"観測間隔状態: {GAP_LABELS[info['gap_state']]}（定期許可Variable・個別結果は未確認）",
        ])
        stats = info.get("statistics")
        if stats is not None:
            coverage = "取得範囲で完了" if stats["run_history_complete"] else "一部のみ"
            jobcov = "確認範囲で完了" if stats["job_statistics_complete"] else "一部のみ・成功数は下限"
            if conflict:
                coverage += "・履歴不一致"
                jobcov = "履歴不一致・取得済み候補のみ"
            lines.extend([
                f"直近{stats['days']}日間（schedule）: {coverage}"
                + {"quick_snapshot": "（簡易全件観測を再利用）",
                   "partial_quick_snapshot": "（観測矛盾のため部分件数のみ）",
                   "paged": "（日次窓の追加取得）"}[stats["source"]],
                f"  観測run数: {stats['observed_runs']}",
                "  run状態: " + (", ".join(
                    f"{STATE_LABELS.get(k, '不明')}={v}" for k, v in sorted(stats["run_states"].items()))
                    or "なし"),
                f"  対象job成功数: {stats['target_job_success_observed']} "
                f"（{jobcov} / 未確認job {stats['target_job_unknown']}）",
                f"  最大観測間隔: {duration(stats['max_observed_interval_seconds'])}",
            ])
        if info["diagnostics"]:
            lines.append("診断: " + "、".join(
                DIAGNOSTICS.get(x, "確認不能") for x in info["diagnostics"]))
        budget = report.get("api_budget")
        cap = f"/{budget['limit_per_target']}" if budget is not None else ""
        lines.append(f"API呼出数: {info['api_calls']}{cap}")
    lines.append(f"\nAPI合計: {report['api_calls']}")
    budget = report.get("api_budget")
    if budget is not None:
        left = budget["remaining"]
        lines.extend([
            f"今回のGET試行数: {budget['attempts']}/{budget['limit_total']} （消費件数の証明ではありません）",
            f"時間予算: {budget['elapsed_seconds']}/{budget['time_limit_seconds']}秒（応答本文 {budget['response_bytes']} bytes）",
            "GitHub API: 匿名 / 残量 " + (f"{left}/{budget['limit']}" if left is not None else "不明"),
            f"リセット予定: {format_time(budget['reset_utc'])}（回復未確認）",
        ])
        quota = report.get("rate_observation", {})
        latest = quota.get("latest", {})
        if latest.get("observed_at") is not None:
            age = quota["age_seconds"]
            quota_labels = {
                "QUOTA_OBSERVED": "残量観測あり",
                "QUOTA_UNKNOWN": "残量不明",
                "QUOTA_HEADER_INVALID": "不正ヘッダー（残量不明）",
                "QUOTA_STALE": "古い観測（現在の残量不明）",
                "QUOTA_CLOCK_RECHECK": "時計不整合（現在の残量不明）",
            }
            kind_labels = {
                "primary": "primary制限を観測", "secondary_possible": "secondary制限の可能性",
                "limited_unknown": "制限種別不明",
            }
            kind = kind_labels.get(latest["kind"])
            lines.append(f"最新応答の予算観測: {format_time(latest['observed_at'])}"
                         f"（{age}秒前、{quota_labels.get(quota['diagnostic'], '残量不明')}）")
            if kind:
                lines.append(f"GitHub側制限情報: {kind}")
        previous = quota.get("previous")
        if left is None and previous is not None and previous.get("observed_at"):
            lines.append(f"以前の正常観測: 残量 {previous['remaining']}/{previous['limit']}"
                         f"（{format_time(previous['observed_at'])}、現在値ではありません）")
        if budget["warning"] == "low":
            lines.append("予算警告: API残量が少なくなっています（観測結果の不完全性とは別）。")
        elif budget["warning"] == "unknown":
            lines.append("予算情報: 安全に表示できる直近の残量がありません（観測結果とは別）。")
    if report["retry_after_seconds"] is not None:
        lines.append(f"Retry-After: {report['retry_after_seconds']}秒（自動再試行なし）")
    if report["partial"]:
        lines.append("一部の結果は未確認。成功扱いや要求再投稿はしないでください。")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description="公開Actionsの稼働状況を読み取り専用で表示。")
    parser.add_argument("--days", type=int, choices=range(1, WINDOW_DAYS + 1),
                        metavar="1..30", help="直近N日間の詳細統計（上限あり・通常表示相当も含む・毎回fresh取得）")
    parser.add_argument("--json", action="store_true", help="固定schemaのJSON出力")
    args = parser.parse_args(argv)
    try:
        report = observe(days=args.days, progress=lambda line: print(line, file=sys.stderr, flush=True))
    except KeyboardInterrupt:
        print("観測を中断しました。個別要求の結果は未確認です。", file=sys.stderr)
        return 130
    print(json.dumps(report, ensure_ascii=False, indent=2) if args.json else render(report))
    return 1 if report["partial"] else 0


if __name__ == "__main__":
    sys.exit(main())
