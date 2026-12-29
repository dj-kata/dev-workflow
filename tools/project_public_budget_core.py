"""Canonical source for the embedded, standard-library budget block.

Generate the identical regions in the standalone owner CLIs with
``python tools/sync_public_budget.py``. This file is not deployed/imported.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import re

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
