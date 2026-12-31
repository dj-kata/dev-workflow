"""P13 A1a: owner-local standing-policy *proposal* manager.

No GitHub write path, credential loader, Project or private-ledger reader.
The policy format is the existing P9 v1 format, not an authorization.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from http.client import HTTPException, IncompleteRead, RemoteDisconnected
from email.utils import parsedate_to_datetime
import math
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
    from .project_api import REPOSITORY_IDS, EXECUTION_REPOSITORIES
    from .project_request_worker import StandingPolicy, Rejected, MAX_ITEMS, MAX_POLICY_BYTES, timestamp, json_exact
    from .project_request_ingress import REQUEST_EVENTS
except ImportError:
    from project_api import REPOSITORY_IDS, EXECUTION_REPOSITORIES
    from project_request_worker import StandingPolicy, Rejected, MAX_ITEMS, MAX_POLICY_BYTES, timestamp, json_exact
    from project_request_ingress import REQUEST_EVENTS

# Candidate importer is a reviewed sibling in the pinned distribution.
# Fail closed with a fixed diagnostic if it is absent.
try:
    if __package__:
        from .project_standing_candidates import import_candidates
    else:
        from project_standing_candidates import import_candidates
except ImportError:
    import_candidates = None

UTC = timezone.utc
JST = timezone(timedelta(hours=9))
START_MARGIN = timedelta(minutes=5)
STATE_BYTES = 256 * 1024
MAX_RESPONSE = 4 * 1024 * 1024
MAX_GETS = MAX_ITEMS + 4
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
    """Fixed local diagnostic; structured details never contain raw input/API/OS errors."""

    def __init__(self, code, *, diagnostic=None, attempted=True, batch=None):
        super().__init__(code)
        self.diagnostic = diagnostic or code
        self.attempted = attempted
        self.batch = batch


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


def parse_jst(value):
    try:
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}(?::[0-9]{2})?", value):
            raise ValueError
        fmt = "%Y-%m-%d %H:%M:%S" if len(value) == 19 else "%Y-%m-%d %H:%M"
        return datetime.strptime(value, fmt).replace(tzinfo=JST).astimezone(UTC)
    except (ValueError, TypeError, OverflowError):
        raise PlanError("TIME_INVALID") from None


def local_time(value):
    try:
        return f"{value.astimezone(JST).isoformat(sep=' ',timespec='seconds')} JST / {stamp(value)} UTC"
    except (ValueError, OverflowError):
        raise PlanError("TIME_INVALID") from None


def interval_text(delta):
    seconds = max(0, int(delta.total_seconds()))
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, sec = divmod(rest, 60)
    if sec or delta.microseconds:
        tail = f"{sec}秒" if not delta.microseconds else f"{sec}.{delta.microseconds:06d}秒"
    else:
        tail = ""
    return ("".join(part for part in (f"{days}日" if days else "", f"{hours}時間" if hours else "",
                                      f"{minutes}分" if minutes else "", tail) if part) or "0秒")


def remaining_label(delta):
    if delta <= timedelta(0):
        return "期限切れ"
    minutes = int(delta.total_seconds()//60)
    if not minutes:
        return "残り1分未満"
    days, rem = divmod(minutes, 1440)
    hours, mins = divmod(rem, 60)
    text = (f"{days}日{hours}時間" if days else
            f"{hours}時間{mins}分" if hours else f"{mins}分")
    return f"残り約{text}"


def dual(value):
    try:
        return f"{stamp(value)} / {value.astimezone(JST).isoformat(timespec='seconds')} JST"
    except (ValueError, OverflowError):
        return f"{stamp(value)} / JST表示不能"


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


def draft_repositories():
    return tuple(REPOSITORY_IDS)


def draft_only(key):
    return key[0] not in EXECUTION_REPOSITORIES


def display_url(key):
    return key_url(key) + ("（ローカル案のみ・実行未許可）" if draft_only(key) else "")


def policy_dict(policy):
    return {
        "version": 2 if any(draft_only(k) for k, _ in policy.items) else 1,
        "not_before": stamp(policy.not_before), "expires_at": stamp(policy.expires_at),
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
    return (repo in draft_repositories() and type(number) is int and
            0 < number <= 2**31-1 and kind in ("issue", "pr"))


def parse_url(raw):
    # Exact canonical link only. No host aliases, userinfo, port, escaped
    # path, query/fragment, or redirect resolution.
    match = re.fullmatch(r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/(issues|pull)/([1-9][0-9]{0,9})", raw)
    need(match is not None, "URL_INVALID")
    repo, path, number = match.groups()
    key = repo, int(number), "issue" if path == "issues" else "pr"
    need(repo in draft_repositories(), "URL_NOT_ALLOWED")
    need(0 < key[1] <= 2**31-1, "URL_INVALID")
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
    diagnostic: str | None = None
    attempted: bool = True
    stage: str = "content"
    observed_at: datetime | None = None
    observed_mono: float | None = None

    @property
    def completed(self):
        return self.code == "OK" and self.state in ("Completed", "Merged")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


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


def public_error(code, diagnostic=None, *, attempted=True):
    return PlanError(code, diagnostic=diagnostic, attempted=attempted)


class PublicMetadata:
    """Anonymous, bounded fixed-path GET; no extra quota lookup or retry."""
    def __init__(self, *, opener=None, monotonic=time.monotonic, now=clock):
        self.opener = opener or urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        self.monotonic, self.now = monotonic, now
        self.calls = 0
        self.deadline = 0.0
        self.budget = ApiBudget(now=now, monotonic=monotonic)
        self.batch_rate_block = False
        self.required = 0
        self.progress = None
        self.confirm_recheck = None
        self.probe_once = False
        self.probe_pending = False
        self.bytes_read = 0
        self._progress_start = self._progress_last = 0.0
        self._progress_done = self._progress_total = 0

    @property
    def rate(self):
        return self.budget.rate

    def observe_headers(self, headers, status):
        self.budget.observe(headers, status)
        if self.rate.kind != "unknown" or (status >= 400 and self.rate.retry_fence is not None):
            self.batch_rate_block = True

    def estimate(self, keys):
        keys = set(keys)
        return len(keys) + len({k[0] for k in keys})

    def quota_before_get(self, required):
        disposition = self.budget.estimate(required)
        if disposition == "blocked" or self.batch_rate_block:
            raise public_error("PUBLIC_RATE_LIMIT", attempted=False)
        if self.probe_once:
            # Owner explicitly reported external recovery. Only the first
            # necessary GET is allowed to re-observe; no additional GET.
            self.probe_once = False
            self.probe_pending = True
            return
        if disposition == "short":
            raise public_error("PUBLIC_RATE_LIMIT", "QUOTA_ESTIMATE_SHORT", attempted=False)
        if self.probe_pending:
            self.probe_pending = False
            if disposition == "unknown":
                raise public_error("PUBLIC_RATE_LIMIT", "QUOTA_UNKNOWN", attempted=False)

    def notify_progress(self, *, complete=False):
        if self.progress is None:
            return
        sample = self.monotonic()
        if complete or sample-self._progress_last >= 5:
            self.progress("end" if complete else "reading", self._progress_done,
                          self._progress_total, self.calls,
                          int(max(0, sample-self._progress_start)), self.required, None)
            self._progress_last = sample

    def get(self, path):
        need(any(path == f"/repos/{repo}" or re.fullmatch(
            re.escape(f"/repos/{repo}") + r"/(?:issues|pulls)/[1-9][0-9]{0,9}", path)
            for repo in draft_repositories()), "PUBLIC_PATH")
        self.quota_before_get(max(1, self.required-self.calls))
        if self.calls >= MAX_GETS:
            raise public_error("PUBLIC_BUDGET", "PUBLIC_CALL_LIMIT", attempted=False)
        remaining = self.deadline - self.monotonic()
        if remaining <= 0:
            raise public_error("PUBLIC_BUDGET", "PUBLIC_TIME_BUDGET", attempted=False)
        url = "https://api.github.com" + path
        req = urllib.request.Request(url, method="GET", headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "dev-workflow-standing-plan-read-only",
            "X-GitHub-Api-Version": "2022-11-28",
        })
        self.calls += 1
        phase = "open"
        headers_seen = False
        try:
            with self.opener.open(req, timeout=min(API_TIMEOUT, remaining)) as response:
                self.observe_headers(getattr(response, "headers", None), response.status)
                headers_seen = True
                if response.geturl() != url or 300 <= response.status < 400:
                    raise public_error("PUBLIC_IDENTITY", "PUBLIC_REDIRECT")
                if response.status != 200:
                    raise public_error("PUBLIC_IDENTITY", "PUBLIC_RESPONSE")
                phase = "body"
                declared = header_int(header_value(getattr(response, "headers", None), "Content-Length"))
                if declared is not None and declared > MAX_RESPONSE:
                    raise public_error("PUBLIC_RESPONSE_LIMIT")
                raw = response.read(MAX_RESPONSE + 1)
                self.bytes_read += len(raw)
                if declared is not None and len(raw) < declared:
                    raise public_error("PUBLIC_UNAVAILABLE", "PUBLIC_INTERRUPTED")
                if declared is not None and len(raw) > declared:
                    raise public_error("PUBLIC_RESPONSE")
                if len(raw) > MAX_RESPONSE:
                    raise public_error("PUBLIC_RESPONSE_LIMIT")
                if self.monotonic() > self.deadline:
                    raise public_error("PUBLIC_BUDGET", "PUBLIC_TIME_BUDGET")
                try:
                    obj = exact_json(raw.decode("utf-8"))
                except PlanError as exc:
                    raise public_error(str(exc), "PUBLIC_RESPONSE") from None
                except UnicodeError:
                    raise public_error("PUBLIC_UNAVAILABLE", "PUBLIC_RESPONSE") from None
                need(type(obj) is dict, "PUBLIC_RESPONSE")
                return obj
        except urllib.error.HTTPError as exc:
            code = exc.code
            self.observe_headers(exc.headers, code)
            headers_seen = True
            limited = code == 429 or code == 403 and self.rate.kind != "unknown"
            try:
                exc.close()
            except (OSError, HTTPException):
                pass
            if limited:
                raise public_error("PUBLIC_RATE_LIMIT") from None
            if 300 <= code < 400:
                raise public_error("PUBLIC_REDIRECT") from None
            diagnostic = ("PUBLIC_ACCESS_DENIED" if code in (401, 403) else
                          "PUBLIC_NOT_FOUND" if code in (404, 410) else "PUBLIC_HTTP_ERROR")
            raise public_error("PUBLIC_UNAVAILABLE", diagnostic) from None
        except (IncompleteRead, RemoteDisconnected):
            raise public_error("PUBLIC_UNAVAILABLE", "PUBLIC_INTERRUPTED") from None
        except TimeoutError:
            raise public_error("PUBLIC_UNAVAILABLE", "PUBLIC_TIMEOUT") from None
        except urllib.error.URLError as exc:
            diagnostic = ("PUBLIC_TIMEOUT" if isinstance(exc.reason, TimeoutError) else
                          "PUBLIC_INTERRUPTED" if phase == "body" and isinstance(exc.reason, OSError) else
                          "PUBLIC_CONNECTION")
            raise public_error("PUBLIC_UNAVAILABLE", diagnostic) from None
        except (OSError, HTTPException):
            diagnostic = "PUBLIC_INTERRUPTED" if phase == "body" else "PUBLIC_CONNECTION"
            raise public_error("PUBLIC_UNAVAILABLE", diagnostic) from None
        except (ValueError, UnicodeError):
            raise public_error("PUBLIC_UNAVAILABLE", "PUBLIC_RESPONSE") from None
        finally:
            if not headers_seen:
                # A failed attempt could consume quota, even without headers.
                self.budget.observe(None)
            self.notify_progress()

    def repository(self, repo):
        need(repo in draft_repositories(), "URL_NOT_ALLOWED")
        r = self.get(f"/repos/{repo}")
        if not (r.get("full_name") == repo and r.get("html_url") == f"https://github.com/{repo}" and
                r.get("private") is False and r.get("visibility") == "public" and
                type(r.get("owner")) is dict and r["owner"].get("login") == repo.split("/")[0] and
                ident_number(r.get("id")) and r["id"] == REPOSITORY_IDS[repo]):
            raise public_error("PUBLIC_IDENTITY", "PUBLIC_REPOSITORY_IDENTITY")
        return r["id"]

    def content(self, key, repo_id):
        repo, num, kind = key
        path = f"/repos/{repo}/{'issues' if kind == 'issue' else 'pulls'}/{num}"
        r = self.get(path)
        # For an issue URL the presence of pull_request is a direct type
        # mismatch, before comparing the pull URL to the expected issue URL.
        if kind == "issue" and "pull_request" in r:
            raise public_error("PUBLIC_KIND")
        if not (r.get("html_url") == key_url(key) and r.get("url") == "https://api.github.com"+path
                and type(r.get("number")) is int and r["number"] == num and ident_number(r.get("id"))):
            raise public_error("PUBLIC_IDENTITY", "PUBLIC_CONTENT_IDENTITY")
        try:
            revision = parse_time(r.get("updated_at"))
            need(r.get("state") in ("open", "closed"), "PUBLIC_RESPONSE")
        except PlanError as exc:
            raise public_error(str(exc), "PUBLIC_RESPONSE") from None
        repo_url = f"https://api.github.com/repos/{repo}"
        if kind == "issue":
            if r.get("repository_url") != repo_url:
                raise public_error("PUBLIC_KIND", "PUBLIC_REPOSITORY_IDENTITY")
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
            need(type(base_repo) is dict and type(r.get("merged")) is bool and
                 "merged_at" in r, "PUBLIC_KIND")
            if not (base_repo.get("full_name") == repo and type(base_repo.get("id")) is int and
                    base_repo["id"] == repo_id and base_repo.get("private") is False):
                raise public_error("PUBLIC_KIND", "PUBLIC_REPOSITORY_IDENTITY")
            try:
                if r["merged"]:
                    need(r["state"] == "closed", "PUBLIC_IDENTITY")
                    parse_time(r.get("merged_at"))
                    state = "Merged"
                else:
                    need(r.get("merged_at") is None, "PUBLIC_IDENTITY")
                    state = "Open" if r["state"] == "open" else "Closed / 未マージ"
            except PlanError as exc:
                raise public_error(str(exc), "PUBLIC_RESPONSE") from None
        return Observation(key, (repo_id, r["id"]), safe_title(r.get("title")), state, revision,
                           observed_at=self.now(), observed_mono=self.monotonic())

    def observe(self, keys):
        keys = tuple(sorted(set(keys)))
        need(len(keys) <= MAX_ITEMS and all(key_valid(k) for k in keys), "TARGET_LIMIT")
        self.calls = self.bytes_read = 0
        began = self.monotonic()
        self.deadline = began + API_BUDGET
        self.batch_rate_block = False
        self.required = self.estimate(keys)
        self.probe_once = self.probe_pending = False
        self._progress_start = self._progress_last = began
        self._progress_total, self._progress_done = len(keys), 0
        disposition = self.budget.estimate(self.required)
        if self.progress is not None and keys:
            self.progress("start", 0, len(keys), self.calls, 0, self.required, disposition)
        if disposition == "short" and self.confirm_recheck is not None:
            self.probe_once = bool(self.confirm_recheck())
            # Recheck server fence/estimate again immediately before request.
        repos = {}
        blocked = None
        result = {}
        for index, key in enumerate(keys, 1):
            repo = key[0]
            stage = "repository" if repo not in repos or isinstance(repos[repo], PlanError) else "content"
            try:
                if blocked:
                    raise public_error(str(blocked), blocked.diagnostic, attempted=False)
                if repo not in repos:
                    try:
                        repos[repo] = self.repository(repo)
                    except PlanError as exc:
                        repos[repo] = exc
                        raise
                if isinstance(repos[repo], PlanError):
                    previous = repos[repo]
                    raise public_error(str(previous), previous.diagnostic, attempted=False)
                stage = "content"
                result[key] = self.content(key, repos[repo])
            except PlanError as exc:
                code = str(exc)
                if code in ("PUBLIC_RATE_LIMIT", "PUBLIC_BUDGET") or exc.diagnostic == "PUBLIC_ACCESS_DENIED":
                    blocked = exc
                result[key] = Observation(key, None, code=code, diagnostic=exc.diagnostic,
                                          attempted=exc.attempted, stage=stage,
                                          observed_at=self.now(), observed_mono=self.monotonic() if self.progress is not None else None)
            self._progress_done = index
            self.notify_progress(complete=index == len(keys))
        return result


@dataclass(frozen=True)
class BatchFailure:
    inputs: int
    targets: tuple
    observations: tuple
    rate: RateInfo
    calls: int | None


def batch_error(api, keys, fresh, observations):
    return PlanError("PUBLIC_TARGET_RECHECK", batch=BatchFailure(
        len(keys), tuple(fresh), tuple(observations[k] for k in fresh),
        getattr(api, "rate", RateInfo()), getattr(api, "calls", None) if isinstance(api, PublicMetadata) else None))


@dataclass(frozen=True)
class LocalScope:
    """Draft data only. No worker authorization method."""
    not_before: datetime
    expires_at: datetime
    items: tuple


@dataclass(frozen=True)
class Proposal:
    policy: StandingPolicy | LocalScope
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
    need(type(obj["version"]) is int and obj["version"] in (1, 2))
    if obj["version"] == 2:
        # Local v2 is never accepted by the worker, known import or applied records.
        entries = obj["items"]
        need(type(entries) is list and 0 < len(entries) <= MAX_ITEMS)
        need(len(compact(obj).encode()) <= MAX_POLICY_BYTES, "POLICY_INVALID")
        start, end = parse_time(obj["not_before"]), parse_time(obj["expires_at"])
        need(timedelta(0) < end - start <= timedelta(days=30))
        items = {}
        for entry in entries:
            need(type(entry) is dict and set(entry) == {"repository", "number", "kind", "events"})
            key = entry["repository"], entry["number"], entry["kind"]
            need(key_valid(key) and key not in items)
            need(type(entry["events"]) is list and events_valid(entry["events"]))
            items[key] = frozenset(entry["events"])
        need(any(draft_only(key) for key in items))
        return LocalScope(start, end, tuple(items.items()))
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
        if isinstance(policy, LocalScope):
            need(pair[0] == REPOSITORY_IDS[key[0]], "PUBLIC_IDENTITY")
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
    need(isinstance(proposal.policy, StandingPolicy) and bool(proposal.policy.items))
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
        draft = self.draft.payload() if self.draft else None
        return {"version": draft["policy"]["version"] if draft else 1,
                "known": self.known.payload() if self.known else None,
                "last_applied": self.last_applied.payload() if self.last_applied else None,
                "draft": draft}

    @classmethod
    def parse(cls, raw):
        try:
            data = exact_json(raw)
            need(type(data) is dict and set(data) == {"version", "known", "last_applied", "draft"}
                 and type(data["version"]) is int and data["version"] in (1, 2))
            known, applied = checked_record(data["known"]), checked_record(data["last_applied"])
            need(applied is None or applied.source == "owner_reported_applied")
            if known and known.source == "owner_reported_applied":
                need(known == applied)
            draft = checked_proposal(data["draft"]) if data["draft"] is not None else None
            need(data["version"] == (2 if draft and isinstance(draft.policy, LocalScope) else 1))
            if data["version"] == 2:
                ids = draft.ids()
                need(all(k in ids for k in draft.items() if draft_only(k)))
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


DISPLAY_TTL_SECONDS = 600


@dataclass(frozen=True)
class DisplayObservation:
    observation: Observation
    observed_at: datetime
    observed_mono: float
    generation: int


class Planner:
    def __init__(self, state, api, *, now=clock):
        self.state, self.api, self.now = state, api, now
        self.proposal = state.draft or (state.known.proposal if state.known else None)
        self.observations = {}
        self.display_observations = {}
        self.display_generation = 0
        self.display_clock = getattr(api, "monotonic", time.monotonic)
        self.history, self.repo_history = identity_fences(state_proposals(state))

    def display_record(self, observations, *, replace_all=False):
        if replace_all:
            self.display_observations.clear()
        self.display_generation += 1
        wall, mono = self.now(), self.display_clock()
        for key, obs in observations.items():
            # Observation timestamps come from the actual result when available.
            # A 0-GET refusal is only the time of this failed operation.
            self.display_observations[key] = DisplayObservation(
                obs, obs.observed_at or wall,
                mono if obs.observed_mono is None else obs.observed_mono,
                self.display_generation)

    def fresh_rows(self, keys):
        # A missing result can never inherit an earlier positive observation.
        keys = tuple(keys)
        rows = self.api.observe(keys)
        return {k: rows.get(k, Observation(k, None, code="PUBLIC_UNAVAILABLE", attempted=False,
                                          diagnostic="PUBLIC_RESPONSE")) for k in keys}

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

    def preview_expiry(self, *, new=False, expires_at=None, duration=None):
        """Freeze one future boundary for choice, display and exact 30d."""
        if new:
            need(self.state.known is None and self.proposal is None, "IMPORT_OR_DISCARD_FIRST")
            start = boundary(self.now())
        else:
            old = self.require_draft()
            start = max(old.policy.not_before, self.known_start() or old.policy.not_before,
                        boundary(self.now()))
        need((expires_at is None) != (duration is None), "TIME_INVALID")
        try:
            end = start + duration if duration is not None else expires_at
            need(timedelta(0) < end-start <= timedelta(days=30), "WINDOW_INVALID")
        except (TypeError, OverflowError, ValueError):
            raise PlanError("TIME_INVALID") from None
        # Validate both UTC and JST representability before displaying.
        local_time(start)
        local_time(end)
        return start, end

    def set_expiry_window(self, window, *, new=False):
        start, end = window
        need(start > self.now(), "BOUNDARY_EXPIRED")
        need(timedelta(0) < end-start <= timedelta(days=30), "WINDOW_INVALID")
        if new:
            need(self.state.known is None and self.proposal is None, "IMPORT_OR_DISCARD_FIRST")
            self.proposal = validate(Proposal(LocalScope(start, end, ())))
        else:
            old = self.require_draft()
            need(start >= max(old.policy.not_before, self.known_start() or old.policy.not_before),
                 "BOUNDARY_BEFORE_KNOWN")
            plan = validate(Proposal(LocalScope(start, end, old.policy.items), old.identities))
            self.remember(plan)
            self.proposal = plan
            self.display_observations.clear()

    def new(self, expiry):
        self.set_expiry_window(self.preview_expiry(new=True, expires_at=expiry), new=True)

    def import_policy(self, raw, owner_applied=False):
        policy = policy_parse(raw)
        base = validate(Proposal(policy))
        observations = self.fresh_rows(base.items())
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
        self.display_record(observations, replace_all=True)

    def refresh(self):
        plan = self.require_draft()
        # Old operational evidence is replaced, including 0-GET refusal.
        self.observations = self.fresh_rows(plan.items())
        self.display_record(self.observations, replace_all=True)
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
        plan = validate(Proposal(LocalScope(start, until, tuple(sorted(items.items()))),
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
        validate(Proposal(LocalScope(start, until, tuple(sorted(preview.items()))),
                          tuple(sorted(ids.items()))))
        observations = self.fresh_rows(fresh)
        checked = {}
        for key in fresh:
            obs = observations.get(key, Observation(key, None, code="PUBLIC_UNAVAILABLE",
                                                   attempted=False, diagnostic="PUBLIC_RESPONSE"))
            if obs.identity is not None:
                diagnostic = None
                if self.repo_history.get(key[0], obs.identity[0]) != obs.identity[0]:
                    diagnostic = "PUBLIC_REPOSITORY_IDENTITY"
                elif self.history.get(key, obs.identity) != obs.identity or obs.identity in ids.values():
                    diagnostic = "PUBLIC_CONTENT_IDENTITY"
                elif any(rec and key in rec.proposal.items() and
                         rec.proposal.ids().get(key) != obs.identity
                         for rec in (self.state.known, self.state.last_applied)):
                    diagnostic = "PUBLIC_CONTENT_IDENTITY"
                if diagnostic:
                    obs = replace(obs, identity=None, code="PUBLIC_IDENTITY", diagnostic=diagnostic)
                else:
                    items[key] = frozenset(events)
                    ids[key] = obs.identity
            checked[key] = obs
        # Retain legacy exception code for identity fences when all requests
        # completed, but attach per-target structured diagnostics in every
        # failed batch. No draft, history, or observations are mutated.
        if any(obs.identity is None for obs in checked.values()):
            # A failed add is atomic. Only invalidate potentially conflicting
            # display observations; never make successful partial adds visible.
            invalid_repos = {k[0] for k, obs in checked.items()
                             if obs.diagnostic == "PUBLIC_REPOSITORY_IDENTITY" or
                             obs.stage == "repository" and obs.diagnostic in ("PUBLIC_REDIRECT", "PUBLIC_NOT_FOUND")}
            self.display_observations = {k: v for k, v in self.display_observations.items()
                                         if k[0] not in invalid_repos}
            exc = batch_error(self.api, keys, fresh, checked)
            if all(obs.identity is not None or obs.code == "PUBLIC_IDENTITY" for obs in checked.values()):
                raise PlanError("PUBLIC_IDENTITY", batch=exc.batch)
            raise exc
        self.change(items, ids)
        self.observations.update(observations)
        self.display_record(observations)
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
        self.display_observations = {k: v for k, v in self.display_observations.items() if k in items}

    def select_events(self, keys, events):
        old = self.require_draft()
        items = old.items()
        need(events_valid(events) and bool(keys) and set(keys) <= set(items), "SELECTION_INVALID")
        for key in keys:
            items[key] = frozenset(events)
        return self.change(items, old.ids())

    def expiry(self, expires_at):
        old = self.require_draft()
        self.set_expiry_window(self.preview_expiry(expires_at=expires_at))
        return self.proposal != old

    def discard(self, saved):
        self.state = saved
        self.proposal = saved.draft or (saved.known.proposal if saved.known else None)
        self.observations = {}
        self.display_observations.clear()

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
            lines.append(f"{change} {display_url(k)}: {labeled(old.get(k, ()))} → "
                         f"{labeled(new.get(k, ()))}")
        elif extended:
            lines.append(f"期限延長（イベント維持） {display_url(k)}")
    if base == plan:
        lines.append("変更なし")
    if not new:
        lines.append("0件は現行Secret schemaでは無効。ローカル空案のみ。停止・削除を実行しません。")
    return lines


ERRORS = {
    "CANDIDATE_SCHEMA": "候補JSON v1の固定keys・型・イベント・日数を確認してください。",
    "CANDIDATE_LIMIT": "候補は1〜100入力・UTF-8 16KiB以内。",
    "CANDIDATE_DUPLICATE_KEY": "JSON objectの重複keyは拒否します。",
    "CANDIDATE_NOT_ALLOWED": "allowlist外の候補を含むため全体を拒否します。",
    "CANDIDATE_RELATION": "方式Dはexplicit / parent=nullのみ。",
    "CANDIDATE_KIND_CONFLICT": "同じリポジトリ番号でIssue/PRが競合。",
    "CANDIDATE_SELECTION": "新規候補番号・イベント・日数（既存期限KEEP）を明示してください。",
    "CANDIDATE_KEEP_WINDOW": "既存の終了期限の変更はメニュー5で個別確認してください。",
    "CANDIDATE_CHANGED": "選択・ローカル案・候補が変化しました。再確認してください。",
    "CANDIDATE_RECHECK": "公開確認が不完全または変化。候補全体未取込。",
    "CANDIDATE_MODULE_MISSING": "承認済み配布版を再確認してください。",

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
    "PUBLIC_UNAVAILABLE": "公開情報を確認できませんでした。未確認として扱います。",
    "PUBLIC_RATE_LIMIT": "GitHub公開APIの利用制限を観測しました。",
    "QUOTA_ESTIMATE_SHORT": "直近観測残量が今回の必須GET見積りを下回るため、取得前に停止しました。時間経過後に明示再確認してください。",
    "QUOTA_UNKNOWN": "回復の再確認に必要な残量情報を取得できませんでした。以降のGETを停止しました。",
    "PUBLIC_ACCESS_DENIED": "アクセス拒否（403等）。レート制限かどうかも未確認です。",
    "PUBLIC_NOT_FOUND": "対象を取得できませんでした（404等）。不存在・非公開化・移管は断定しません。",
    "PUBLIC_HTTP_ERROR": "HTTP要求失敗。詳細本文は表示しません。",
    "PUBLIC_CONNECTION": "通信に失敗しました。",
    "PUBLIC_INTERRUPTED": "HTTP応答途中で切断されました。",
    "PUBLIC_TIMEOUT": "通信タイムアウト。",
    "PUBLIC_CALL_LIMIT": "CLI内部のAPI呼出上限に達しました。",
    "PUBLIC_TIME_BUDGET": "CLI内部の時間予算を超過しました。",
    "PUBLIC_REPOSITORY_IDENTITY": "公開repository identityが一致しません。",
    "PUBLIC_CONTENT_IDENTITY": "公開Issue/PR identityが一致しません。",
    "PUBLIC_KIND": "Issue/PR種別が一致しません。",
    "PUBLIC_REDIRECT": "リダイレクトを拒否しました。",
    "PUBLIC_RESPONSE": "公開レスポンス形式が不正です。",
    "PUBLIC_RESPONSE_LIMIT": "公開レスポンスの取得上限を超えました。",
    "PUBLIC_IDENTITY": "公開identityが一致しません。",
    "PUBLIC_BUDGET": "CLI内部予算を超過しました。",
    "URL_INVALID": "URL形式が不正です。正規のHTTPS Issue/PR URLを指定してください。",
    "URL_NOT_ALLOWED": "指定repositoryはallowlist対象外です。",
    "TIME_INVALID": "日時形式または実在する日付を確認してください。JST: YYYY-MM-DD HH:MM、UTC: YYYY-MM-DDTHH:MM:SSZ。",
    "SELECTION_INVALID": "表示された番号を選択してください。",
    "EVENT_INVALID": "表示された許可イベントを選択してください。",
    "INPUT_LIMIT": "入力件数またはサイズの上限を超えています。",
    "POLICY_INVALID": "現行v1条件に不適合（1〜100件・16KiB・最大30日・共通期限・許可イベント）。入力/設定案を確認してください。",
}


def observation_description(obs):
    diagnostic = obs.diagnostic or obs.code
    legacy = f"（{obs.code}）" if diagnostic != obs.code else ""
    return (f"{'取得失敗' if obs.attempted else '未照会'} / "
            f"{'repository' if obs.stage == 'repository' else 'Issue/PR'} / "
            f"{diagnostic}{legacy}: {ERRORS.get(diagnostic, '未確認')}")


QUOTA_REASONS = {
    "no_observation": "このセッションではまだ観測なし",
    "age_expired": "観測後5分超過",
    "reset_elapsed": "リセット予定経過、回復未確認",
    "clock_changed": "時計変化検出（wall clockとmonotonicの不整合等）",
    "header_incomplete": "前回応答の残量情報が不完全",
    "resource_mismatch": "前回応答のresourceがcoreではありません",
    "header_invalid": "前回応答の残量ヘッダーが不正",
}


def quota_reason(report):
    return f"{report['diagnostic']}: {QUOTA_REASONS.get(report['reason'], '残量不明')}"


def rate_lines(info, now, *, server_fence=False):
    kind = {"primary": "primary残量枯渇", "secondary_possible": "secondary制限の可能性（確定不可）",
            "limited_unknown": "制限の種類は不明", "unknown": "制限の種類は不明"}
    def display_time(value):
        safe = safe_budget_time(value)
        if safe is None:
            return "不明"
        return f"{safe.astimezone(JST).isoformat(timespec='seconds')} JST / {stamp(safe)}"
    reset = safe_budget_time(info.reset)
    retry_at = safe_budget_time(info.retry_at)
    malformed = (info.diagnostic == "QUOTA_HEADER_INVALID"
                 or (info.reset is not None and reset is None)
                 or (info.retry_at is not None and retry_at is None))
    limit = info.limit if not malformed else None
    remaining = info.remaining if not malformed else None
    # A normal response does not identify a restriction because none was
    # observed. Do not present missing retry headers as abnormal.
    restricted = info.kind != "unknown" or server_fence
    retry_seen = info.retry_fence is not None or info.retry_at is not None
    lines = [f"API残量（最終観測）: {remaining if remaining is not None else '不明'} / {limit if limit is not None else '不明'}",
             f"リセット予定: {display_time(reset)}"]
    if restricted:
        lines.insert(0, kind[info.kind])
    if restricted or retry_seen or malformed:
        lines.append(f"Retry-After: {display_time(retry_at)}")
    if malformed:
        lines.append("QUOTA_HEADER_INVALID: 不正ヘッダー（残量不明）")
    gates = ([reset] if info.remaining == 0 and reset is not None else [])
    if retry_at is not None:
        gates.append(retry_at)
    # Do not imply an earlier retry by displaying only the shorter, safe
    # deadline when the actual controlling fence has no JST representation.
    unshown_fence = ((info.remaining == 0 and (info.reset_fence is not None or info.reset is not None)
                      and reset is None)
                     or ((info.retry_fence is not None or info.retry_at is not None) and retry_at is None))
    minutes = None
    if gates and not unshown_fence:
        try:
            minutes = math.ceil(max(0, (max(gates)-now).total_seconds())/60)
        except (ValueError, TypeError, OverflowError, OSError):
            pass
    if restricted or retry_seen or malformed:
        lines.append("再試行まで: 不明" if minutes is None else
                     f"再試行まで: 約{minutes}分（観測ヘッダーによる目安）")
    return lines


class Menu:
    def __init__(self, store, api, *, read=input, write=print, now=clock,
                 remote_adapter=None, remote_home=None):
        self.store, self.read, self.write = store, read, write
        # Only explicit A1b read-only observation uses these. No default
        # credential loader and no changes to anonymous P19 or P12 transport.
        self.remote_adapter, self.remote_home = remote_adapter, remote_home
        self.saved = store.load()
        self.planner = Planner(self.saved, api, now=now)
        self.failed_add = None
        if isinstance(api, PublicMetadata):
            api.progress = self.public_progress
            api.confirm_recheck = self.confirm_quota_recovery

    def confirm_quota_recovery(self):
        self.say("通常は0GETで停止します。外部で残量回復を確認した場合のみ、最初の必須GETで明示再確認できます。")
        return self.ask("回復を確認済みの場合 RECHECK（その他は停止）: ") == "RECHECK"

    def public_progress(self, phase, done, total, calls, elapsed, required, disposition):
        if phase == "start":
            label = {"blocked": "server制限で停止", "short": "残量不足で0GET停止",
                     "low": "余裕少（残量は予約ではありません）", "ok": "観測上の目安は十分",
                     "unknown": "現在の残量不明"}[disposition]
            report = self.planner.api.budget.report()
            # Report the observation that can currently justify the estimate.
            # The next mandatory GET rechecks fences/remaining independently.
            if report["recent_remaining"] is not None:
                latest = report["latest"]
                quota = (f"残量{latest['remaining']}/{latest['limit']} "
                         f"（{report['age_seconds']}秒前の最終観測、現在の確定残量ではありません）")
            else:
                quota = quota_reason(report)
                # A clock/reset boundary can pass between classification and
                # rendering. Do not describe an obsolete positive estimate as
                # sufficient; the request path still independently rechecks.
                if disposition in ("ok", "low"):
                    label = "現在の残量不明（必須GET直前に再判定）"
            self.say(f"公開情報確認: 必要GET見積り {required}回 / CLI上限 {MAX_GETS}回 / {label} / {quota}")
        else:
            self.say(f"公開情報確認{'終了' if phase == 'end' else '中'}: {done}/{total}対象、GET試行 {calls}/{MAX_GETS}回、経過 {elapsed}/{API_BUDGET}秒")
            if phase == "end":
                self.show_quota()

    def show_quota(self):
        api = self.planner.api
        if not isinstance(api, PublicMetadata):
            return
        report = api.budget.report()
        self.say(f"GitHub API: 匿名 / {report['diagnostic']} / core残量は5分以内の完全な観測のみ見積りに使用")
        if report["diagnostic"] == "QUOTA_OBSERVED":
            self.say(f"最終観測: {dual(api.rate.observed_at)}（{report['age_seconds']}秒前）")
        elif report["previous"] is not None:
            prev = report["previous"]
            self.say(f"以前の観測: {prev['observed_at']}、残量 {prev['remaining']}（現在値ではありません）")
        if report["diagnostic"] == "QUOTA_OBSERVED":
            for line in rate_lines(api.rate, self.planner.now(), server_fence=report["server_fence"]):
                self.say(line)
        else:
            self.say(f"現在のcore残量: 不明 / {quota_reason(report)}。以下は最終応答から得た参考情報（現在値ではありません）。")
            for line in rate_lines(api.rate, self.planner.now(), server_fence=report["server_fence"]):
                self.say(line)
        self.say(f"今回GET: {api.calls}回（試行回数。primary実消費量とは異なります） / 受信 {api.bytes_read} bytes")
        if report["server_fence"]:
            self.say("server制限中は再照会しません。時刻経過だけで回復を保証しません。")

    def cached_list(self):
        p = self.planner
        plan = p.require_draft()
        self.say("前回観測一覧（API使用なし）: 以前の公開観測、最新未確認。認可・整理候補・保存前確認には使いません。")
        now, mono = p.now(), p.display_clock()
        for key in sorted(plan.items()):
            prefix = f"{display_url(key)} [{labeled(plan.items()[key])}]"
            cached = p.display_observations.get(key)
            if cached is None:
                self.say(f"{prefix}: 前回観測なし")
                continue
            elapsed = mono-cached.observed_mono
            wall_elapsed = (now-cached.observed_at).total_seconds()
            if elapsed < 0 or wall_elapsed < 0 or abs(elapsed-wall_elapsed) > RATE_CLOCK_TOLERANCE:
                p.display_observations.pop(key, None)
                self.say(f"{prefix}: 時計変化のため前回観測無効")
                continue
            obs = cached.observation
            observed = f"{'観測' if obs.attempted else '未照会の操作'} {dual(cached.observed_at)}（{int(elapsed)}秒前、期限 {DISPLAY_TTL_SECONDS}秒、batch {cached.generation}）"
            check = obs_code(plan, obs, key)
            if elapsed > DISPLAY_TTL_SECONDS:
                details = "観測期限切れ・状態不明"
                if check != "OK":
                    details += f" / 前回失敗: {self.describe_public_failure(obs) or check}"
            elif check != "OK":
                details = self.describe_public_failure(obs) or check
            else:
                details = f"前回 {obs.state} / {obs.title} / 更新 {stamp(obs.revision)}"
            self.say(f"{prefix}: {observed} / {details}")
        self.say("再確認する場合はメニュー1。今回GET: 0回。")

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
            line = self.ask("")
            if line == "CANCEL":
                return None
            if not line:
                return "\n".join(lines)
            lines.append(line)
            need(len(lines) <= limit and len("\n".join(lines).encode("utf-8")) <= byte_limit, "INPUT_LIMIT")

    def describe_batch(self, batch):
        self.say("【対象一括追加】追加を完了できませんでした。")
        self.say(f"入力: {batch.inputs}件 / 重複・既存除外後: {len(batch.targets)}件")
        rows = batch.observations
        confirmed = sum(obs.identity is not None for obs in rows)
        failed = sum(obs.identity is None and obs.attempted for obs in rows)
        skipped = len(rows)-confirmed-failed
        self.say(f"確認済み: {confirmed}件 / 取得失敗: {failed}件 / 未照会: {skipped}件")
        for obs in rows:
            result = "確認済み（未追加）" if obs.identity is not None else observation_description(obs)
            self.say(f"{display_url(obs.key)}: {result}")
        if any(obs.code == "PUBLIC_RATE_LIMIT" for obs in rows):
            for line in rate_lines(batch.rate, self.planner.now()):
                self.say(line)
        if batch.calls is not None:
            self.say(f"今回GET: {batch.calls}回")
        self.say("設定案は変更していません。リセット・原因解消後に明示操作で再試行できます。")

    def add_targets(self, keys, events):
        try:
            added, dup = self.planner.add(keys, events)
        except PlanError as exc:
            if exc.batch is not None:
                self.failed_add = tuple(keys), tuple(events)
                self.describe_batch(exc.batch)
            raise
        self.failed_add = None
        self.say(f"追加 {added}件、重複維持 {dup}件（既存イベントを変更しません）")
        self.say(f"現在の設定案: {len(self.planner.proposal.items())}件。"
                 + ("ローカル追加完了・GitHub未反映。" if added else "変更なし。"))
        if added:
            self.say("前回観測一覧はメニュー16でAPI使用なしに表示できます。")
        rate = getattr(self.planner.api, "rate", RateInfo())
        if added and rate.remaining == 0:
            self.say("公開GETの残量0を観測しました。次の確認を控えてください。")
            for line in rate_lines(rate, self.planner.now()):
                self.say(line)

    def describe_public_failure(self, obs):
        if obs is not None and obs.identity is None:
            return observation_description(obs)
        return None

    def overview(self):
        p = self.planner
        self.say("━━━━━━━━━━━━━━━━━━━━━━\nGitHub Projects 自動更新管理\n（A1a・ローカル案のみ）")
        if p.proposal is None:
            self.say("対象: 設定案なし / 期限: なし")
        else:
            policy = p.proposal.policy
            now = p.now()
            self.say(f"対象: {len(p.proposal.items())}件 / {len({k[0] for k in p.proposal.items()})}リポジトリ")
            try:
                remaining = remaining_label(policy.expires_at-now)
                jst = policy.expires_at.astimezone(JST).strftime("%Y-%m-%d %H:%M:%S JST")
                self.say(f"期限: {jst}（{remaining}）")
            except (ValueError, OverflowError):
                self.say("期限: JST表示不能（日時を見直してください）")
            if policy.not_before > now:
                self.say("開始待ち（未来の共通開始境界）")
            if p.known_start() is not None and policy.not_before < p.known_start():
                self.say("開始時刻の前倒し案：保存不可、期限を再設定または案を破棄")
        status = "未保存" if p.staged() != self.saved else ("保存済みローカル" if p.proposal else "未設定")
        self.say(f"状態: {status}・GitHub未反映（remote未確認）")
        self.say("━━━━━━━━━━━━━━━━━━━━━━")

    def choose_expiry(self, *, new=False):
        p = self.planner
        if new:
            need(p.state.known is None and p.proposal is None, "IMPORT_OR_DISCARD_FIRST")
        else:
            p.require_draft()
        self.say("有効期限を選択してください（Enter/0で取消）。\n"
                 "1. 24時間    2. 3日間\n"
                 "3. 7日間（おすすめ）    4. 14日間\n"
                 "5. 30日間    6. 日時指定（JST）\n"
                 "7. 日時指定（UTC）" +
                 ("    8. 終了期限維持・開始境界再設定" if not new else "") +
                 "    0. キャンセル")
        if not new and p.require_draft().policy.not_before <= p.now():
            self.say("開始境界は経過済み。終了期限を延長せず未来の開始境界へ再設定できます。")
        raw = self.ask("選択（従来の厳密UTC直接入力も可）: ")
        if not raw or raw == "0":
            self.say("期限を変更しませんでした（取消）。")
            return
        if raw in ("1","2","3","4","5"):
            duration = timedelta(days=(1,3,7,14,30)[int(raw)-1])
            window = p.preview_expiry(new=new, duration=duration)
        elif raw == "8" and not new:
            window = p.preview_expiry(expires_at=p.require_draft().policy.expires_at)
        else:
            if raw == "6":
                text = self.ask("JST (YYYY-MM-DD HH:MM、空欄取消): ")
                if not text:
                    self.say("期限を変更しませんでした（取消）。")
                    return
                expires = parse_jst(text)
            elif raw == "7":
                text = self.ask("UTC (YYYY-MM-DDTHH:MM:SSZ、空欄取消): ")
                if not text:
                    self.say("期限を変更しませんでした（取消）。")
                    return
                expires = parse_time(text)
            else:
                expires = parse_time(raw)
            window = p.preview_expiry(new=new, expires_at=expires)
        start, end = window
        old = p.proposal
        self.say("【ローカル期限案】")
        self.say(f"開始: {local_time(start)}")
        self.say(f"期限: {local_time(end)}")
        self.say(f"有効期間: {interval_text(end-start)}（開始境界から）")
        if old:
            previous = old.policy.expires_at
            delta = end-previous
            label = "期限延長" if delta > timedelta(0) else "期限短縮" if delta < timedelta(0) else "期限維持・開始境界再確認"
            self.say(f"{label}: {local_time(previous)} → {local_time(end)}")
            self.say(f"開始境界: {local_time(old.policy.not_before)} → {local_time(start)}")
            self.say(BOUNDARY_WARNING)
        else:
            self.say("未来の共通開始境界。実適用は行いません（remote未確認）。")
        if self.ask("ローカル案の日時を確認 SET（その他は取消）: ") != "SET":
            self.say("期限を変更しませんでした（取消）。")
            return
        # Use exact previewed boundary, do not re-read the clock to advance
        # start or recalculate the 30-day expiration. Reject expired preview.
        p.set_expiry_window(window,new=new)
        self.say("設定案を作成しました。" if new else
                 "期限変更案を作成しました。" if old != p.proposal else "変更なし。")
        self.say(f"対象: {len(p.proposal.items())}件 / 開始: {local_time(start)}")
        self.say(f"期限: {local_time(end)} / 有効期間: {interval_text(end-start)}")
        self.say("状態: ローカル案・GitHub未反映（remote未確認）")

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
            if isinstance(p.proposal.policy, LocalScope):
                self.say("新規リポジトリを含むローカル案（実行未許可）。適用には使用できません。")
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
                    self.say(f"確認不能（整理候補にしない） {display_url(key)}: {self.describe_public_failure(p.observations.get(key)) or check}")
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
            details = f"{obs.state} / {obs.title} / 更新 {stamp(obs.revision)}" if check == "OK" else self.describe_public_failure(obs) or check
            candidate = " / 整理候補（Project Doneの証拠ではない）" if check == "OK" and obs.completed else ""
            self.say(f"{index}. {display_url(key)} [{labeled(plan.items()[key])}]"
                         f" {details}{candidate}")
        if refresh and any(obs.code == "PUBLIC_RATE_LIMIT" for obs in p.observations.values()):
            for line in rate_lines(getattr(p.api, "rate", RateInfo()), p.now()):
                self.say(line)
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

    def remote_status(self):
        # Import only the approved, fixed sibling module. Missing distribution
        # is a fixed stop, not a fallback to P12/P19 credentials.
        try:
            sibling = Path(__file__).resolve().with_name("project_standing_remote.py")
            if sibling.is_symlink() or not sibling.is_file():
                raise ImportError
            if __package__:
                from . import project_standing_remote as remote
            else:
                import project_standing_remote as remote
        except ImportError:
            self.say("停止: REMOTE_MODULE_REQUIRED / 固定配布ファイルを確認してください。")
            return
        adapter = self.remote_adapter
        if adapter is None:
            adapter = remote.ReadOnlyAdapter(budget=ApiBudget(
                now=self.planner.now, monotonic=time.monotonic))
            self.remote_adapter = adapter
        p = self.planner
        self.say("本人用remote観測（読取のみ・認証は別途承認、実値や旧処理終了を証明しない）。")
        try:
            snapshot = remote.inspect(adapter, self.store, home=self.remote_home)
        except remote.RemoteStop as exc:
            self.say(f"停止: {exc} / remote未確認、反映準備未確認。")
            self.say(f"専用読取 GET試行: {adapter.calls} / 上限 {remote.LIMIT}。")
        else:
            for line in remote.snapshot_lines(snapshot, local_draft=p.proposal is not None,
                                               known_record=p.state.known is not None,
                                               last_applied=p.state.last_applied is not None,
                                               adapter=adapter):
                self.say(line)
        self.say("匿名一覧キャッシュ・ローカル案・本人申告の記録は変更しません。")

    def diff(self):
        p = self.planner
        base = p.state.known.proposal if p.state.known else None
        self.say("比較根拠: 本人の既知コピー/適用申告（remote同一性未確認）" if base else
                 "比較根拠: 既知記録なし。remoteが空とは判定しません。")
        if p.proposal is not None:
            old = base.items() if base else {}
            new = p.proposal.items()
            common = set(old) & set(new)
            self.say(f"差分件数: 追加 {len(set(new)-set(old))} / 削除 {len(set(old)-set(new))} / "
                     f"イベント追加候補 {sum(bool(new[k]-old[k]) for k in common)} / "
                     f"イベント削除候補 {sum(bool(old[k]-new[k]) for k in common)}")
            if base is not None and p.proposal.policy.expires_at < base.policy.expires_at:
                self.say("全対象の期限短縮案（既存対象も変更）。実反映には別の本人承認が必要。")
        for line in diff_lines(base, p.proposal):
            self.say(line)
        self.say(BOUNDARY_WARNING)
        self.say(SCOPE_WARNING)
        self.say("差分確認完了。設定案・GitHubは変更していません。")

    def save(self):
        self.diff()
        p = self.planner
        if p.staged() == self.saved:
            self.say("変更なし。保存操作不要。")
            return
        proposal = p.require_draft()
        if p.state.known and proposal.policy.expires_at > p.state.known.proposal.policy.expires_at:
            if self.ask("既存全対象を含む期限延長案です。確認 EXTEND: ") != "EXTEND":
                self.say("保存を取り消しました。")
                return
        if self.ask("ローカル保存のみ。確認 SAVE（その他は取消）: ") != "SAVE":
            self.say("保存を取り消しました。")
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
                    self.say(f"{display_url(key)}: {self.describe_public_failure(p.observations.get(key)) or code}")
            if any(obs.code == "PUBLIC_RATE_LIMIT" for obs in p.observations.values()):
                for line in rate_lines(getattr(p.api, "rate", RateInfo()), p.now()):
                    self.say(line)
            if self.ask("未確認のローカル案としてのみ保存 SAVE_UNVERIFIED: ") != "SAVE_UNVERIFIED":
                self.say("保存を取り消しました。")
                return
            need(proposal.policy.not_before > p.now(), "BOUNDARY_EXPIRED")
        self.store.save(p.staged())
        self.saved = p.staged()
        self.say(f"ローカル案を保存しました。対象: {len(p.proposal.items())}件。remote未確認・未変更。Secret反映ではありません。")

    def run(self):
        self.say("設定案の管理のみ。Secret実値・GitHubの反映状況は確認できません。")
        while True:
            p = self.planner
            before = p.staged()
            try:
                self.overview()
                self.say("1. 対象一覧（公開再確認）    2. 対象一括追加\n"
                         "3. 対象一括削除    4. 許可イベント変更\n"
                         "5. 有効期限変更案    6. 完了済み整理候補\n"
                         "7. 差分確認    8. 設定案保存\n"
                         "9. 既知policy明示import    10. 新規空案\n"
                         "11. 未保存変更破棄    12. ローカル案破棄\n"
                         "13. 本人適用記録表示    14. 直前失敗入力の再試行\n"
                         "15. 安全上の注意・ヘルプ    16. 前回観測一覧（API使用なし）\n"
                         "17. AI候補JSON一括取込（ローカル案のみ）\n"
                         "18. 本人用remote状態観測（読取のみ）\n"
                         "0. 終了")
                action = self.ask("選択: ")
                if action == "0":
                    if p.staged() != self.saved and self.ask("未保存の変更があります。破棄して終了 DISCARD: ") != "DISCARD":
                        self.say("終了を取り消しました。")
                        continue
                    self.failed_add = None
                    return 0
                if action == "1":
                    self.status()
                    self.list(refresh=True)
                elif action == "16":
                    self.cached_list()
                elif action == "17":
                    need(import_candidates is not None, "CANDIDATE_MODULE_MISSING")
                    import_candidates(self, sys.modules[__name__])
                elif action == "18":
                    self.remote_status()
                elif action == "2":
                    p.require_draft()
                    self.failed_add = None
                    raw = self.multiline("Issue/PR URLを一括貼付", MAX_ITEMS, MAX_POLICY_BYTES)
                    if not raw:
                        self.say("追加を取り消しました。")
                        continue
                    keys = [parse_url(line) for line in raw.splitlines()]
                    events = self.choose_events()
                    if events:
                        self.add_targets(keys, events)
                    else:
                        self.say("追加を取り消しました。")
                elif action == "14":
                    if self.failed_add is None:
                        self.say("このセッションに再試行できる失敗入力はありません。")
                    else:
                        keys, events = self.failed_add
                        self.say("再試行候補（未保存・公開情報を再取得）:")
                        for key in sorted(set(keys)):
                            self.say(f"{display_url(key)}: {labeled(events)}")
                        if self.ask("再検証する RETRY（その他は取消）: ") == "RETRY":
                            self.add_targets(keys, events)
                        else:
                            self.say("再試行を取り消しました。")
                elif action in ("3", "4", "6"):
                    keys = self.list(refresh=action == "6", cleanup=action == "6")
                    selected = self.choose_keys(keys)
                    if not selected:
                        self.say("変更を取り消しました。")
                        continue
                    if action == "4":
                        events = self.choose_events()
                        if events:
                            prior = p.require_draft().items()
                            count = sum(prior[k] != frozenset(events) for k in selected)
                            p.select_events(selected, events)
                            self.say(f"許可イベント変更: {count}件 / 現在の設定案: {len(prior)}件。"
                                     + ("ローカル案に反映しました。" if count else "変更なし。"))
                        else:
                            self.say("イベント変更を取り消しました。")
                    else:
                        self.say("削除候補: " + " ".join(display_url(k) for k in selected))
                        if self.ask("ローカル案から削除 REMOVE: ") == "REMOVE":
                            p.remove(selected)
                            self.say(f"ローカル案から削除: {len(selected)}件 / 残り: {len(p.proposal.items())}件。")
                        else:
                            self.say("削除を取り消しました。")
                elif action in ("5", "10"):
                    self.choose_expiry(new=action == "10")
                elif action == "7":
                    self.diff()
                elif action == "8":
                    self.save()
                elif action == "9":
                    raw = self.multiline("本人保全済みの既知v1 policy（remote読戻し不可）を貼付", 1000, MAX_POLICY_BYTES)
                    if not raw:
                        self.say("読込を取り消しました。")
                        continue
                    policy = policy_parse(raw)
                    for line in diff_lines(p.state.known.proposal if p.state.known else None, Proposal(policy)):
                        self.say(line)
                    self.say("既存ローカル編集を置換する案です。公開identityは現在の観測のみ。"
                             "本人申告の適用記録なら APPLIED、既知コピーなら IMPORT。")
                    choice = self.ask("確認（IMPORT / APPLIED / 取消）: ")
                    if choice in ("IMPORT", "APPLIED"):
                        p.import_policy(raw, owner_applied=choice == "APPLIED")
                        self.say(f"読込済み（未保存）。対象: {len(p.proposal.items())}件。remote実値の確認ではありません。")
                        for key in p.proposal.items():
                            obs = p.observations.get(key)
                            check = obs_code(p.proposal, obs, key)
                            if check != "OK":
                                self.say(f"{display_url(key)}: {self.describe_public_failure(obs) or check}")
                        if any(obs.code == "PUBLIC_RATE_LIMIT" for obs in p.observations.values()):
                            for line in rate_lines(getattr(p.api, "rate", RateInfo()), p.now()):
                                self.say(line)
                    else:
                        self.say("読込を取り消しました。")
                elif action == "11":
                    if p.staged() == self.saved:
                        self.say("未保存の変更なし。")
                    elif self.ask("未保存変更のみ破棄 DISCARD: ") == "DISCARD":
                        p.discard(self.saved)
                        self.failed_add = None
                        self.say(f"未保存変更を破棄しました。対象: {len(p.proposal.items()) if p.proposal else 0}件。")
                    else:
                        self.say("破棄を取り消しました。")
                elif action == "12":
                    if self.saved.draft is None:
                        self.say("保存済みローカル案なし。変更なし。")
                    elif self.ask("保存済みローカル案を破棄（既知・本人申告記録は保持） DISCARD: ") == "DISCARD":
                        # Explicit durable discard, no remote effect.
                        next_state = replace(self.saved, draft=None)
                        count = len(self.saved.draft.items())
                        self.store.save(next_state)
                        self.saved = next_state
                        p.discard(next_state)
                        self.failed_add = None
                        self.say(f"保存済みローカル案（{count}件）を破棄しました。既知・本人申告記録は保持しました。")
                    else:
                        self.say("破棄を取り消しました。")
                elif action == "13":
                    rec = p.state.last_applied
                    if rec is None:
                        self.say("本人適用記録なし")
                    else:
                        self.say(f"本人申告のみ {dual(rec.noted_at)}（remote実値ではありません）")
                        for line in diff_lines(None, rec.proposal):
                            self.say(line)
                elif action == "15":
                    self.status()
                    self.say(BOUNDARY_WARNING)
                    self.say(EVENT_WARNING)
                    self.say("有効期限の起算点は未来の共通開始境界。既存開始より前倒しせず、30日以内です。"
                             "Secret実値の照会・実適用・停止操作は行いません。")
                else:
                    self.say("選択肢を確認してください。")
            except PlanError as exc:
                self.say(f"停止: {exc} / {ERRORS.get(str(exc), '入力または確認条件を見直してください。')}")
                if str(exc).startswith("STATE_"):
                    return 1
                if p.staged() == before:
                    self.say("設定案は維持しました。GitHubは未変更です。")
            except (EOFError, KeyboardInterrupt, UnicodeError):
                self.failed_add = None
                self.say("中断：未保存変更は反映しません。remote未変更。")
                return 1


def main(argv=None):
    ap = argparse.ArgumentParser(description="P13 A1a standing policy ローカル設定案（書込みAPIなし）")
    ap.add_argument("command", nargs="?", choices=("menu", "status"), default="menu")
    ap.add_argument("--hold-on-exit", action="store_true")
    # Fixed dedicated owner-only storage. Never use P12/P10 path, current
    # working tree, XDG overrides or credential directories.
    args = ap.parse_args(argv)
    if import_candidates is None:
        print("停止: CANDIDATE_MODULE_MISSING / 承認済み配布版を再確認してください。")
        return 1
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
