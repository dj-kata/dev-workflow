"""B1 pre-claim/write budget estimates. No independent quota endpoint calls."""
from datetime import datetime, timedelta, timezone
import re
import time


class BudgetError(Exception):
    pass


class Budget:
    # Conservative low-volume envelope. Not a guarantee of GitHub capacity.
    MIN_SECONDS = 240
    TERMINAL_SECONDS = 90
    # REST PATs can share one owner budget; GraphQL uses a separate point pool.
    RESERVES = {"automatic": 30, "ledger": 100, "witness": 100, "project": 100}
    EXPECTED = {"automatic": "core", "ledger": "core", "witness": "core",
                "project": "graphql"}
    MAX_FIELDS = 3

    def __init__(self, clock=lambda: datetime.now(timezone.utc), monotonic=time.monotonic):
        self.clock = clock
        self.monotonic = monotonic
        self.last = (clock(), monotonic())
        self.observed = {}
        self.group_remaining = None
        self.invalid = set()
        self.job_end = None
        self.comment_pages = None
        self.clock_invalid = False

    def _now(self):
        now, mono = self.clock(), self.monotonic()
        before, prior = self.last
        self.last = (now, mono)
        if (self.clock_invalid or mono < prior or now < before
                or abs((now-before).total_seconds()-(mono-prior)) > 5):
            self.clock_invalid = True
            raise BudgetError("B1_CLOCK_RECHECK")
        return now

    def observer(self, name):
        def receive(headers):
            # Malformed limits are recorded; they cannot stop healthy legacy
            # paths just because their receipt happened during a v2 wake.
            try:
                now = self._now()
                def integer(key):
                    raw = headers.get(key)
                    if type(raw) is not str or not re.fullmatch(r"[0-9]{1,12}", raw):
                        raise ValueError
                    return int(raw)
                limit = integer("X-RateLimit-Limit")
                remaining = integer("X-RateLimit-Remaining")
                reset = datetime.fromtimestamp(integer("X-RateLimit-Reset"), timezone.utc)
                if (headers.get("X-RateLimit-Resource") != self.EXPECTED[name]
                        or headers.get("Retry-After") is not None
                        or not 0 <= remaining <= limit
                        or limit <= 0 or reset <= now or reset > now+timedelta(hours=2)):
                    raise ValueError
                old = self.observed.get(name)
                if old and (old[1] != reset or remaining > old[0]):
                    raise ValueError
                self.observed[name] = remaining, reset
                if name in ("ledger", "witness"):
                    # Pinned separate credentials do not imply separate
                    # user-level buckets. Conservatively debit every response.
                    if self.group_remaining is None:
                        self.group_remaining = remaining
                    else:
                        self.group_remaining = min(remaining, self.group_remaining-1)
            except (ValueError, TypeError, OverflowError, OSError, AttributeError, BudgetError):
                self.invalid.add(name)
        return receive

    def set_job(self, job_started, pages):
        self.job_end = job_started + timedelta(minutes=15)
        if type(pages) is not int or not 1 <= pages <= 100:
            raise BudgetError("B1_PAGES_RECHECK")
        self.comment_pages = pages

    def check(self, deadline, *, claiming=False):
        now = self._now()
        if self.job_end is None or self.comment_pages is None or self.invalid:
            raise BudgetError("B1_QUOTA_RECHECK")
        until = min(deadline, self.job_end)
        seconds = (until-now).total_seconds()
        minimum = (max(self.MIN_SECONDS, (2*(self.comment_pages+7)+14)*0.5+200*0.5+8*5+60)
                   if claiming else self.TERMINAL_SECONDS)
        if seconds < minimum:
            raise BudgetError("B1_TIME_RECHECK")
        # No reset crossing: server may be returning stale data at a boundary.
        for name, reserve in self.RESERVES.items():
            row = self.observed.get(name)
            if row is None or row[1] <= until or row[0] < reserve:
                raise BudgetError("B1_QUOTA_RECHECK")
        required = 160 if claiming else 72
        if self.group_remaining is None or self.group_remaining < required+100:
            raise BudgetError("B1_QUOTA_RECHECK")
        if self.observed["automatic"][0] < self.RESERVES["automatic"]+(2*(self.comment_pages+7)+14 if claiming else 8):
            raise BudgetError("B1_QUOTA_RECHECK")
        # GraphQL point cost is not HTTP count. Reserve a conservative
        # per-query ceiling until measured against real schema complexity.
        if self.observed["project"][0] < 100+(32*25 if claiming else 8*25):
            raise BudgetError("B1_GRAPHQL_RECHECK")


    def check_terminal(self):
        """Reserve a failed receipt without authorizing another Project call.

        Project/automatic quota failure or expired approval does not make
        the independent ledger writers unsafe by itself. Never use this
        narrower test to begin a claim or a mutation. Time discontinuities,
        writer quota/header failures and insufficient terminal margin stop.
        """
        now = self._now()
        until = now + timedelta(seconds=self.TERMINAL_SECONDS)
        if self.job_end is None or until > self.job_end:
            raise BudgetError("B1_TERMINAL_TIME_RECHECK")
        for name in ("ledger", "witness"):
            row = self.observed.get(name)
            if name in self.invalid or row is None or row[1] <= until or row[0] < self.RESERVES[name]:
                raise BudgetError("B1_TERMINAL_QUOTA_RECHECK")
        if self.group_remaining is None or self.group_remaining < 72+100:
            raise BudgetError("B1_TERMINAL_QUOTA_RECHECK")
