"""R7: UTC/JST display bounds must not weaken a UTC-only server fence."""
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from io import BytesIO, StringIO
import json
import unittest
from unittest.mock import patch
import urllib.error

from tools import project_public_budget_core as c
from tools import project_schedule_status as s
from tools import project_standing_plan as p
from test_project_public_budget import Clock, headers
from test_project_standing_plan import A, END, NOW, REPO, MemoryStore, identity
import test_project_standing_plan as standing
import test_project_schedule_status as schedule

# Last second representable in JST, first overflowing JST,
# last representable in UTC, first overflowing UTC.
RESET_BOUNDS = (253402268399, 253402268400, 253402300799, 253402300800)
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def utc_epoch(epoch):
    return EPOCH + timedelta(seconds=epoch)


def quota(epoch, left=52, retry=None):
    h = {"X-RateLimit-Limit": "60", "X-RateLimit-Remaining": str(left),
         "X-RateLimit-Resource": "core", "X-RateLimit-Reset": str(epoch)}
    if retry is not None:
        h["Retry-After"] = retry
    return h


class ParserBoundaryTests(unittest.TestCase):
    def test_reset_epoch_bounds_identical_in_both_clis(self):
        for parser in (c.rate_info, p.rate_info, s.rate_info):
            for i, epoch in enumerate(RESET_BOUNDS):
                with self.subTest(parser=parser.__module__, epoch=epoch):
                    info = parser(quota(epoch), NOW, 200)
                    self.assertEqual(info.valid, i == 0)
                    self.assertEqual(info.diagnostic,
                                     "QUOTA_OBSERVED" if i == 0 else "QUOTA_HEADER_INVALID")
                    self.assertEqual(info.reset, utc_epoch(epoch) if i == 0 else None)
                    self.assertEqual(info.reset_fence, utc_epoch(epoch) if i < 3 else None)
                    self.assertEqual(info.remaining, 52)  # parsed, not displayed/adopted if invalid
                    self.assertEqual(info.kind, "unknown")

    def test_retry_after_seconds_and_http_date_boundaries(self):
        good_reset = str(int((NOW + timedelta(minutes=30)).timestamp()))
        for mode in ("seconds", "date"):
            for i, epoch in enumerate(RESET_BOUNDS):
                if mode == "seconds":
                    # Unlike a 12 digit bound, the overflow occurs at the
                    # addition of a syntactically valid duration to now.
                    retry = str(epoch - int((NOW - EPOCH).total_seconds()))
                else:
                    retry = (format_datetime(utc_epoch(epoch), usegmt=True) if i < 3
                             else "Sat, 1 Jan 10000 00:00:00 GMT")
                with self.subTest(mode=mode, epoch=epoch):
                    info = c.rate_info(quota(good_reset, retry=retry), NOW, 403)
                    self.assertEqual(info.valid, i == 0)
                    self.assertEqual(info.diagnostic, "QUOTA_OBSERVED" if i == 0 else "QUOTA_HEADER_INVALID")
                    self.assertEqual(info.retry_at, utc_epoch(epoch) if i == 0 else None)
                    self.assertEqual(info.retry_fence, utc_epoch(epoch) if i < 3 else None)
                    self.assertEqual(info.kind, "secondary_possible" if i < 3 else "limited_unknown")
        for retry in ("Fri, 31 Dec 9999 23:59:59 -0100",
                      "999999999999", "SECRET malformed"):
            with self.subTest(invalid_retry=retry):
                info = c.rate_info(quota(good_reset, retry=retry), NOW, 429)
                self.assertEqual(info.diagnostic, "QUOTA_HEADER_INVALID")
                self.assertIsNone(info.retry_at)
                self.assertIsNone(info.retry_fence)
        # email.utils intentionally maps some short/zero-prefixed legacy
        # years to the twentieth/twenty-first century; keep that old parser
        # contract. Exercise UTC underflow directly at the conversion layer.
        self.assertIsNone(c.safe_budget_time(datetime(1, 1, 1,
                            tzinfo=timezone(timedelta(hours=1)))))

    def test_report_masks_bad_quota_without_reviving_previous(self):
        clock = Clock()
        b = c.ApiBudget(now=clock.now, monotonic=clock.monotonic)
        b.observe(headers(55), 200)
        for epoch in RESET_BOUNDS[1:]:
            b.observe(quota(epoch), 200)
            report = b.report()
            self.assertEqual(report["diagnostic"], "QUOTA_HEADER_INVALID")
            self.assertIsNone(b.recent_remaining())
            self.assertEqual(b.estimate(100), "unknown")
            self.assertIsNone(report["latest"]["remaining"])
            self.assertIsNone(report["latest"]["limit"])
            self.assertIsNone(report["latest"]["reset"])
            self.assertEqual(report["previous"]["remaining"], 55)
            self.assertIsNone(report["recent_remaining"])
            self.assertNotIn(str(epoch), json.dumps(report))

    def test_utc_only_primary_fence_and_other_headers_do_not_shorten(self):
        for epoch in RESET_BOUNDS[1:3]:
            with self.subTest(epoch=epoch):
                clock = Clock()
                b = c.ApiBudget(now=clock.now, monotonic=clock.monotonic)
                # Valid remaining=0/UTC-only reset still has primary semantics.
                r = b.observe(quota(epoch, 0, "30"), 200)
                until = (utc_epoch(epoch) - NOW).total_seconds()
                self.assertEqual(r.kind, "primary")
                self.assertEqual(b.fence_until, until)
                self.assertTrue(b.blocked())
                self.assertEqual(b.estimate(1), "blocked")
                self.assertIsNone(b.report()["latest"]["remaining"])
                self.assertIsNone(b.report()["latest"]["reset"])
                # A later, shorter header, even after 60 seconds, cannot
                # shorten the existing long UTC-only fence.
                clock.advance(120)
                b.observe(quota(RESET_BOUNDS[3], 0, "30"), 429)
                self.assertEqual(b.fence_until, until)
                self.assertTrue(b.blocked())
                b.observe(headers(), 200)
                self.assertEqual(b.fence_until, until)
                self.assertTrue(b.blocked())
                # Probe monotonic expiry with UTC wall clock supplied in range.
                clock.advance(until - clock.mono - 1)
                self.assertTrue(b.blocked())
                clock.advance(1)
                self.assertFalse(b.blocked())

    def test_invalid_reset_still_obeys_zero_and_valid_retry_after(self):
        for retry, seconds in ((None, 60), ("120", 120)):
            for left in (0, 52):
                if retry is None and left != 0:
                    continue
                with self.subTest(retry=retry, left=left):
                    clock = Clock()
                    b = c.ApiBudget(now=clock.now, monotonic=clock.monotonic)
                    b.observe(quota(RESET_BOUNDS[3], left, retry), 403 if retry else 200)
                    self.assertEqual(b.rate.diagnostic, "QUOTA_HEADER_INVALID")
                    self.assertEqual(b.fence_until, seconds)
                    self.assertTrue(b.blocked())
                    clock.advance(seconds - 1)
                    self.assertTrue(b.blocked())
                    clock.advance(1)
                    self.assertFalse(b.blocked())

    def test_retry_fence_utc_only_and_valid_reset_survive_invalid_peer(self):
        # A UTC-only Retry-After dominates a shorter primary reset, whatever
        # the error status; a valid reset dominates an unparseable Retry-After.
        long = utc_epoch(RESET_BOUNDS[1])
        retry = format_datetime(long, usegmt=True)
        reset = int((NOW + timedelta(minutes=5) - EPOCH).total_seconds())
        for status, left in ((403, 52), (429, 0), (503, 52)):
            with self.subTest(status=status, left=left):
                clock = Clock()
                b = c.ApiBudget(now=clock.now, monotonic=clock.monotonic)
                b.observe(quota(reset, left, retry), status)
                self.assertEqual(b.rate.diagnostic, "QUOTA_HEADER_INVALID")
                self.assertIsNone(b.rate.retry_at)
                self.assertEqual(b.rate.retry_fence, long)
                self.assertIsNone(b.report()["latest"]["retry_at"])
                self.assertEqual(b.fence_until, (long - NOW).total_seconds())
                clock.advance(300)
                self.assertTrue(b.blocked())
        clock = Clock()
        b = c.ApiBudget(now=clock.now, monotonic=clock.monotonic)
        b.observe(quota(reset, 0, "SECRET invalid"), 429)
        self.assertEqual(b.fence_until, 300)
        self.assertEqual(b.rate.diagnostic, "QUOTA_HEADER_INVALID")
        clock.advance(299)
        self.assertTrue(b.blocked())
        clock.advance(1)
        self.assertFalse(b.blocked())


class CliBoundaryTests(unittest.TestCase):
    def schedule_fixture(self, epoch, left=52):
        fake = schedule.ScheduleStatusTests().normal()
        original = fake.open
        def opened(req, timeout):
            response = original(req, timeout)
            response.headers.update(quota(epoch, left))
            return response
        fake.open = opened
        return fake

    def test_p17_text_detail_json_full_success(self):
        for i, epoch in enumerate(RESET_BOUNDS):
            for days in (None, 7):
                for as_json in (False, True):
                    with self.subTest(epoch=epoch, days=days, json=as_json):
                        fake = self.schedule_fixture(epoch)
                        original = s.observe
                        def observed(*, days, progress=None):
                            api = s.PublicAPI(detail=days is not None, opener=fake,
                                              utcnow=lambda: schedule.NOW, clock=lambda: 0,
                                              progress=progress)
                            return original(days=days, api=api, now=schedule.NOW)
                        args = ([] if days is None else ["--days", str(days)]) + (["--json"] if as_json else [])
                        with patch.object(s, "observe", side_effect=observed), \
                             patch("sys.stdout", new_callable=StringIO) as out, \
                             patch("sys.stderr", new_callable=StringIO) as err:
                            self.assertEqual(s.main(args), 0)
                        self.assertEqual(len(fake.requests), 8)
                        stdout = out.getvalue()
                        self.assertIn("観測終了", err.getvalue())
                        self.assertNotIn("Traceback", stdout + err.getvalue())
                        if as_json:
                            result = json.loads(stdout)
                            self.assertFalse(result["partial"])
                            self.assertEqual(result["api_calls"], 8)
                            self.assertEqual(result["rate_observation"]["diagnostic"],
                                             "QUOTA_OBSERVED" if i == 0 else "QUOTA_HEADER_INVALID")
                            latest = result["rate_observation"]["latest"]
                            self.assertEqual(latest["remaining"], 52 if i == 0 else None)
                            self.assertEqual(result["api_budget"]["remaining"], 52 if i == 0 else None)
                            if i:
                                self.assertIsNone(latest["reset"])
                                self.assertIsNone(result["api_budget"]["reset_utc"])
                        elif i:
                            self.assertIn("不正ヘッダー（残量不明）", stdout)
                            self.assertIn("残量 不明", stdout)
                            self.assertNotIn("52/60", stdout)
                        else:
                            self.assertIn("残量 52/60", stdout)
                            self.assertIn("9999-12-31 23:59:59 JST", stdout)
                        if i:
                            self.assertNotIn(str(epoch), stdout + err.getvalue())

    def test_p17_defensive_format_time(self):
        self.assertIn("9999-12-31 23:59:59 JST", s.format_time("9999-12-31T14:59:59Z"))
        for value in ("9999-12-31T15:00:00Z", "9999-12-31T23:59:59.999999Z",
                      "10000-01-01T00:00:00Z", "SECRET raw", 123):
            self.assertEqual(s.format_time(value), "表示不能（不明）")

    def test_p17_partial_retained_when_required_get_is_blocked(self):
        for epoch in RESET_BOUNDS[1:]:
            for days in (None, 7):
                with self.subTest(epoch=epoch, days=days):
                    fake = self.schedule_fixture(epoch, 0)
                    report = fake.report(days)
                    self.assertTrue(report["partial"])
                    self.assertEqual(report["api_calls"], 1)
                    self.assertIn("rate_limit", report["targets"][0]["diagnostics"])
                    self.assertEqual(report["rate_observation"]["diagnostic"], "QUOTA_HEADER_INVALID")
                    self.assertEqual(report["rate_observation"]["latest"]["kind"], "primary")
                    self.assertIn("primary制限", s.render(report))
                    with patch.object(s, "observe", return_value=report), \
                         patch("sys.stdout", new_callable=StringIO) as out:
                        self.assertEqual(s.main(["--json"]), 1)
                        self.assertTrue(json.loads(out.getvalue())["partial"])

    def test_p17_http_retry_after_bad_reset_and_utc_only_retry(self):
        cases = (
            (quota(RESET_BOUNDS[3], 52, "120"), 120, 403),
            (quota(RESET_BOUNDS[3], 0, "120"), 120, 429),
            (quota(RESET_BOUNDS[0], 52, format_datetime(utc_epoch(RESET_BOUNDS[1]), usegmt=True)), None, 403),
            (quota(RESET_BOUNDS[0], 52, format_datetime(utc_epoch(RESET_BOUNDS[1]), usegmt=True)), None, 503),
        )
        for h, wait, status in cases:
            with self.subTest(status=status, wait=wait):
                fake = schedule.Fake()
                def fail(url, *_):
                    raise urllib.error.HTTPError(url, status, "SECRET", h, BytesIO(b"SECRET"))
                fake.override = fail
                report = fake.report()
                self.assertTrue(report["partial"])
                self.assertEqual(report["api_calls"], 1)
                self.assertEqual(report["retry_after_seconds"], wait)
                self.assertIn("server_error" if status == 503 else "rate_limit",
                              report["targets"][0]["diagnostics"])
                self.assertEqual(report["rate_observation"]["diagnostic"], "QUOTA_HEADER_INVALID")
                self.assertTrue(report["rate_observation"]["server_fence"])
                self.assertNotIn("SECRET", s.render(report) + json.dumps(report))

    def standing_fixture(self, epoch, left=52, retry=None):
        h = quota(epoch, left, retry)
        op = standing.R11StructuredDiagnostics.HeaderOpener(
            {REPO: h, REPO + "/issues/1": h})
        clock = Clock()
        api = p.PublicMetadata(opener=op, now=clock.now, monotonic=clock.monotonic)
        output = []
        menu = p.Menu(MemoryStore(), api, read=lambda _: "", write=output.append, now=clock.now)
        menu.planner.new(END)
        return api, op, menu, output

    def test_p13_display_boundary_and_confirmed_identity(self):
        for i, epoch in enumerate(RESET_BOUNDS):
            with self.subTest(epoch=epoch):
                api, op, menu, output = self.standing_fixture(epoch)
                menu.add_targets([A], ("working",))
                self.assertEqual(len(op.calls), 2)
                self.assertEqual(menu.planner.observations[A].identity, identity(A))
                self.assertEqual(api.budget.recent_remaining(), 52 if i == 0 else None)
                rendered = "\n".join(output)
                if i:
                    self.assertIn("QUOTA_HEADER_INVALID", rendered)
                    self.assertIn("API残量（最終観測）: 不明 / 不明", rendered)
                    self.assertNotIn("52 / 60", rendered)
                    self.assertNotIn(str(epoch), rendered)
                else:
                    self.assertIn("API残量（最終観測）: 52 / 60", rendered)
                    self.assertIn("9999-12-31T23:59:59", rendered)

    def test_p13_defensive_rate_line_for_unsafe_direct_timestamp(self):
        info = p.RateInfo(limit=60, remaining=0, reset=utc_epoch(RESET_BOUNDS[1]),
                          kind="primary", valid=True, diagnostic="QUOTA_OBSERVED")
        rendered = "\n".join(p.rate_lines(info, NOW))
        self.assertIn("QUOTA_HEADER_INVALID", rendered)
        self.assertIn("API残量（最終観測）: 不明 / 不明", rendered)
        self.assertIn("再試行まで: 不明", rendered)
        self.assertNotIn("9999-", rendered)

    def test_p13_batch_failure_masks_bad_quota_and_keeps_fence(self):
        for epoch in RESET_BOUNDS[1:]:
            with self.subTest(epoch=epoch):
                api, op, menu, output = self.standing_fixture(epoch, 0, "120")
                before = menu.planner.staged()
                with self.assertRaisesRegex(p.PlanError, "PUBLIC_TARGET_RECHECK"):
                    menu.add_targets([A], ("working",))
                self.assertEqual(menu.planner.staged(), before)
                self.assertEqual(len(op.calls), 1)
                self.assertTrue(api.budget.blocked())
                rendered = "\n".join(output)
                self.assertIn("primary残量枯渇", rendered)
                self.assertIn("QUOTA_HEADER_INVALID", rendered)
                self.assertIn("API残量（最終観測）: 不明 / 不明", rendered)
                expected = "再試行まで: 不明" if epoch < RESET_BOUNDS[3] else "再試行まで: 約2分"
                self.assertIn(expected, rendered)

    def test_p13_error_retry_after_and_invalid_display(self):
        for retry in ("120", format_datetime(utc_epoch(RESET_BOUNDS[1]), usegmt=True)):
            with self.subTest(retry=retry):
                api, op, menu, output = self.standing_fixture(RESET_BOUNDS[3], 52, retry)
                op.overrides[REPO] = urllib.error.HTTPError(
                    "unused", 403, "SECRET", quota(RESET_BOUNDS[3], 52, retry), BytesIO(b"SECRET"))
                before = menu.planner.staged()
                with self.assertRaisesRegex(p.PlanError, "PUBLIC_TARGET_RECHECK"):
                    menu.add_targets([A], ("working",))
                self.assertEqual(menu.planner.staged(), before)
                self.assertEqual(len(op.calls), 1)
                self.assertTrue(api.budget.blocked())
                rendered = "\n".join(output)
                self.assertIn("secondary制限の可能性", rendered)
                self.assertIn("QUOTA_HEADER_INVALID", rendered)
                self.assertNotIn("52 / 60", rendered)
                self.assertNotIn("SECRET", rendered)
                self.assertIn("再試行まで: 約2分" if retry == "120" else "再試行まで: 不明", rendered)
