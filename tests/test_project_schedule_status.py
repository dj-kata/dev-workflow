"""P17 C-PR1: 公開Actions観測の合成fixture（実通信・認証なし）。"""
from collections import Counter
from datetime import datetime, timedelta, timezone
from io import BytesIO, StringIO
from http.client import IncompleteRead
import json
import os
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit, parse_qs
import unittest
from unittest.mock import patch

from tools import project_schedule_status as s

UTC = timezone.utc
NOW = datetime(2026, 12, 29, 3, 0, 0, tzinfo=UTC)
P9, P6 = s.TARGETS


def at(hours=0, minutes=0):
    return NOW - timedelta(hours=hours, minutes=minutes)


def run(target=P9, ident=11, *, event="schedule", created=None, attempt=1,
        status="completed", conclusion="success", **extra):
    return dict(id=ident, workflow_id=target.workflow_id, path=target.path,
                head_branch="main", created_at=s.utc_text(created or at(minutes=30)),
                run_attempt=attempt, event=event, status=status,
                conclusion=conclusion, **extra)


def job(raw, target=P9, *, status="completed", conclusion="success",
        started=None, completed=None, **extra):
    created = s.timestamp(raw["created_at"])
    return dict(id=raw["id"] + 1000, run_id=raw["id"],
                run_attempt=raw["run_attempt"], head_branch="main",
                name=target.job, status=status, conclusion=conclusion,
                started_at=s.utc_text(started or created + timedelta(seconds=2)),
                completed_at=s.utc_text(completed or created + timedelta(seconds=5)),
                **extra)


class Response:
    def __init__(self, url, payload, headers=None, raw=None):
        self.url = url
        self.status = 200
        self.headers = headers or {}
        self.raw = json.dumps(payload).encode() if raw is None else raw

    def geturl(self):
        return self.url

    def read(self, n):
        return self.raw[:n]

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class Fake:
    def __init__(self):
        self.rows = {t.workflow_id: [] for t in s.TARGETS}
        self.jobs = {}
        self.states = {t.workflow_id: "active" for t in s.TARGETS}
        self.requests = []
        self.calls = Counter()
        self.override = None

    def add(self, target, raw, *jobs):
        self.rows[target.workflow_id].append(raw)
        self.jobs[(raw["id"], raw["run_attempt"])] = list(jobs)

    def open(self, request, timeout):
        self.requests.append((request, timeout))
        u = urlsplit(request.full_url)
        path, q = u.path, {k: v[0] for k, v in parse_qs(u.query).items()}
        self.calls[path] += 1
        if self.override:
            response = self.override(request.full_url, path, q, self.calls[path])
            if response is not None:
                return response
        for target in s.TARGETS:
            base = s.workflow_path(target)
            if path == base:
                return Response(request.full_url, dict(
                    id=target.workflow_id, path=target.path, state=self.states[target.workflow_id],
                    created_at="2026-12-20T00:00:00Z"))
            if path == base + "/runs":
                lo, hi = map(s.timestamp, q["created"].split(".."))
                rows = sorted(
                    [r for r in self.rows[target.workflow_id]
                     if lo <= s.timestamp(r["created_at"]) <= hi
                     and (q.get("event") is None or r["event"] == q["event"])],
                    key=lambda r: (r["created_at"], r["id"]), reverse=True)
                size, page = int(q["per_page"]), int(q["page"])
                selected = rows[(page - 1) * size:page * size]
                headers = {}
                if len(rows) > page * size:
                    params = dict(q, page=str(page + 1))
                    headers["Link"] = (
                        f'<{s.BASE}{path}?{urlencode(params)}>; rel="next"')
                return Response(request.full_url,
                                dict(total_count=len(rows), workflow_runs=selected), headers)
        parts = path.split("/")
        if len(parts) >= 8 and parts[-1] == "jobs" and parts[-3] == "attempts":
            rows = self.jobs.get((int(parts[-4]), int(parts[-2])), [])
            return Response(request.full_url, dict(total_count=len(rows), jobs=rows))
        raise AssertionError("Unexpected path")

    def api(self, detail=False):
        return s.PublicAPI(detail=detail, opener=self, utcnow=lambda: NOW,
                           clock=lambda: 0)

    def report(self, detail=None):
        return s.observe(now=NOW, days=detail, api=self.api(detail is not None))


class ScheduleStatusTests(unittest.TestCase):
    def normal(self):
        fake = Fake()
        for target, ident in ((P9, 11), (P6, 21)):
            raw = run(target, ident)
            fake.add(target, raw, job(raw, target))
        return fake

    def test_normal_bounded_unauthenticated_read_only(self):
        fake = self.normal()
        with patch.dict(os.environ, {"GITHUB_TOKEN": "do-not-use-secret",
                                    "GH_TOKEN": "other-secret"}):
            report = fake.report()
        self.assertFalse(report["partial"])
        self.assertEqual(report["api_calls"], 8)
        for t in report["targets"]:
            self.assertEqual(t["gap_state"], "normal")
            self.assertEqual(t["schedule_success"]["job"]["state"], "success")
            self.assertEqual(t["any_success"]["job"]["state"], "success")
        for request, timeout in fake.requests:
            self.assertEqual(request.get_method(), "GET")
            self.assertTrue(request.full_url.startswith(s.BASE + s.PREFIX))
            self.assertFalse(request.has_header("Authorization"))
            self.assertFalse(request.has_header("Proxy-authorization"))
            self.assertNotIn("secret", str(request.header_items()))
            self.assertGreater(timeout, 0)
        rendered = s.render(report)
        self.assertIn("個別要求の成功", rendered)
        self.assertIn("定期許可Variable", rendered)

    def test_only_issue_comment_and_long_schedule_gap(self):
        fake = Fake()
        old = run(created=at(hours=7))
        new = run(ident=12, event="issue_comment", created=at(minutes=1))
        fake.add(P9, old, job(old))
        fake.add(P9, new, job(new))
        target = fake.report()["targets"][0]
        self.assertEqual(target["gap_state"], "long_gap")
        self.assertEqual(target["schedule_run"]["run_id"], old["id"])
        self.assertEqual(target["any_success"]["run"]["run_id"], new["id"])

    def test_issue_comment_only_no_schedule(self):
        fake = Fake()
        raw = run(event="issue_comment")
        fake.add(P9, raw, job(raw))
        target = fake.report()["targets"][0]
        self.assertEqual(target["gap_state"], "not_observed")
        self.assertIsNone(target["schedule_run"])
        self.assertEqual(target["any_success"]["job"]["state"], "success")

    def test_latest_observed_completion_can_be_from_older_run(self):
        fake = Fake()
        early = run(ident=11, created=at(hours=2))
        late = run(ident=12, event="issue_comment", created=at(hours=1))
        fake.add(P9, early, job(early, completed=at(minutes=1)))
        fake.add(P9, late, job(late, completed=at(minutes=20)))
        t = fake.report()["targets"][0]
        self.assertEqual(t["any_run"]["run_id"], 12)
        self.assertEqual(t["any_success"]["run"]["run_id"], 11)
        self.assertEqual(t["any_success"]["job"]["completed_at"], s.utc_text(at(minutes=1)))

    def test_boolean_attempt_is_not_a_valid_job_attempt(self):
        fake = Fake()
        raw = run()
        fake.add(P9, raw, dict(job(raw), run_attempt=True))
        self.assertIn("job_identity", fake.report()["targets"][0]["diagnostics"])

    def test_arbitrary_strings_are_not_rendered(self):
        fake = Fake()
        raw = run(event="untrusted-secret", status="secret-status",
                  conclusion="secret-result", display_title="also-secret")
        fake.add(P9, raw, job(raw))
        report = fake.report()
        self.assertNotIn("secret", s.render(report) + json.dumps(report))

    def test_gate_and_target_job_skipped(self):
        fake = self.normal()
        raw = run(ident=12, conclusion="skipped", created=at(minutes=5))
        target = job(raw, conclusion="skipped")
        gate = dict(target, name="gate")
        fake.add(P9, raw, gate, target)
        info = fake.report()["targets"][0]
        self.assertEqual(info["schedule_run"]["conclusion"], "skipped")
        self.assertEqual(info["schedule_job"]["state"], "skipped")
        self.assertEqual(info["schedule_success"]["run"]["run_id"], 11)

    def test_green_run_no_target_job_not_success(self):
        fake = Fake()
        raw = run()
        fake.add(P9, raw, dict(job(raw), name="gate"))
        report = fake.report()
        t = report["targets"][0]
        self.assertEqual(t["schedule_run"]["conclusion"], "success")
        self.assertEqual(t["schedule_job"]["state"], "unknown")
        self.assertIsNone(t["schedule_success"]["job"])
        self.assertTrue(report["partial"])
        self.assertIn("target_job_unconfirmed", t["diagnostics"])

    def test_job_name_exact_and_multiple_rejected(self):
        for names in (("Process",), ("process", "process")):
            with self.subTest(names=names):
                fake = Fake()
                raw = run()
                fake.add(P9, raw, *(dict(job(raw), name=n) for n in names))
                self.assertEqual(fake.report()["targets"][0]["schedule_job"]["state"], "unknown")

    def test_failed_run_with_explicit_job_success_separate(self):
        fake = Fake()
        raw = run(conclusion="failure")
        fake.add(P9, raw, job(raw))
        t = fake.report()["targets"][0]
        self.assertEqual(t["schedule_run"]["conclusion"], "failure")
        self.assertEqual(t["schedule_success"]["job"]["state"], "success")

    def test_run_states_and_job_states(self):
        for state, conclusion in (("queued", None), ("waiting", None),
                                  ("in_progress", None), ("completed", "cancelled"),
                                  ("completed", "failure"), ("completed", "skipped")):
            with self.subTest(state=state, conclusion=conclusion):
                fake = Fake()
                raw = run(status=state, conclusion=conclusion)
                fake.add(P9, raw, job(raw, status=state, conclusion=conclusion))
                t = fake.report()["targets"][0]
                self.assertEqual(t["schedule_run"]["status"], state)
                self.assertEqual(t["schedule_job"]["state"],
                                 conclusion if state == "completed" else state)
                self.assertIsNone(t["schedule_success"]["job"])

    def test_attempt_specific_endpoint_no_mix(self):
        fake = Fake()
        raw = run(attempt=2)
        fake.add(P9, raw, dict(job(raw), run_attempt=1))
        t = fake.report()["targets"][0]
        self.assertIn("job_identity", t["diagnostics"])
        self.assertIsNone(t["schedule_success"]["job"])
        self.assertTrue(any("/attempts/2/jobs" in r.full_url for r, _ in fake.requests))
        self.assertFalse(any("/attempts/1/jobs" in r.full_url for r, _ in fake.requests))

    def test_exact_retry_attempt_observed_as_such(self):
        fake = Fake()
        raw = run(attempt=2)
        fake.add(P9, raw, job(raw))
        t = fake.report()["targets"][0]
        self.assertEqual(t["schedule_success"]["run"]["run_attempt"], 2)

    def test_empty_and_disabled_not_same(self):
        fake = Fake()
        t = fake.report()["targets"][0]
        self.assertEqual(t["gap_state"], "not_observed")
        self.assertTrue(t["schedule_history_complete"])
        fake.states[P9.workflow_id] = "disabled_manually"
        self.assertEqual(fake.report()["targets"][0]["gap_state"], "workflow_disabled")

    def test_api_failure_not_empty_history(self):
        fake = Fake()
        def override(url, path, q, count):
            if path.endswith("/runs"):
                raise HTTPError(url, 404, "not for display", {}, BytesIO(b"private"))
        fake.override = override
        report = fake.report()
        self.assertEqual(report["targets"][0]["gap_state"], "unknown")
        self.assertFalse(report["targets"][0]["schedule_history_complete"])
        self.assertIn("http_404", report["targets"][0]["diagnostics"])
        self.assertTrue(report["partial"])
        self.assertNotIn("not for display", s.render(report))

    def test_threshold_boundaries(self):
        for target in s.TARGETS:
            for index, hours in enumerate(target.thresholds):
                with self.subTest(target=target.name, hours=hours):
                    before = s.Run(1, 1, "schedule", at(hours=hours) + timedelta(seconds=1),
                                   "completed", "success")
                    boundary = s.Run(2, 1, "schedule", at(hours=hours),
                                     "completed", "success")
                    labels = ["normal", "caution", "long_gap", "urgent_check"]
                    self.assertEqual(s.gap_state("active", s.History([before]), NOW, target)[0],
                                     labels[index])
                    self.assertEqual(s.gap_state("active", s.History([boundary]), NOW, target)[0],
                                     labels[index + 1])

    def test_daily_stats_and_date_boundary(self):
        fake = Fake()
        before_midnight = run(ident=12, created=datetime(2026, 12, 28, 23, 59, 59, tzinfo=UTC))
        midnight = run(ident=13, created=datetime(2026, 12, 29, 0, 0, 0, tzinfo=UTC))
        future = run(ident=14, created=NOW + timedelta(seconds=1))
        fake.add(P9, before_midnight, job(before_midnight))
        fake.add(P9, midnight, job(midnight))
        fake.add(P9, future, job(future))
        r = fake.report(1)
        t = r["targets"][0]["statistics"]
        self.assertTrue(t["run_history_complete"])
        self.assertTrue(t["job_statistics_complete"])
        self.assertEqual(t["observed_runs"], 2)
        self.assertEqual(t["target_job_success_observed"], 2)
        self.assertEqual(t["max_observed_interval_seconds"], 1)
        self.assertIn("2026-12-29 08:59:59 JST",
                      s.format_time("2026-12-28T23:59:59Z"))
        self.assertIn("2026-12-29 00:00:00 JST",
                      s.format_time("2026-12-28T15:00:00Z"))
        self.assertNotIn("14", [str(x["schedule_run"]["run_id"])
                               for x in r["targets"] if x["schedule_run"]])

    def many(self, size=105):
        fake = Fake()
        for i in range(size):
            raw = run(ident=100+i, created=at(minutes=1, hours=0)-timedelta(seconds=i))
            fake.add(P9, raw, job(raw))
        return fake

    def test_detail_reuses_complete_quick_schedule_snapshot(self):
        fake = self.normal()
        for target in s.TARGETS:
            older = run(target, ident=target.workflow_id,
                        created=at(hours=5))
            fake.add(target, older, job(older, target))
        r = fake.report(7)
        self.assertFalse(r["partial"])
        self.assertEqual(r["api_calls"], 10)  # 両workflowの追加jobのみ
        self.assertFalse(any("/runs?" in req.full_url and "per_page=100" in req.full_url
                             for req, _ in fake.requests))
        for t in r["targets"]:
            stats = t["statistics"]
            self.assertEqual(stats["source"], "quick_snapshot")
            self.assertTrue(stats["job_statistics_complete"])
            self.assertEqual(stats["observed_runs"], 2)

    def test_reused_snapshot_remains_partial_for_job_attempt_mismatch(self):
        fake = self.normal()
        older = run(ident=13, created=at(hours=4))
        fake.add(P9, older, dict(job(older), run_attempt=2))
        r = fake.report(7)
        t = r["targets"][0]["statistics"]
        self.assertEqual(t["source"], "quick_snapshot")
        self.assertTrue(t["run_history_complete"])
        self.assertFalse(t["job_statistics_complete"])
        self.assertEqual(t["target_job_unknown"], 1)
        self.assertEqual(t["target_job_success_observed"], 1)
        self.assertTrue(r["partial"])

    def test_pagination_complete_run_stats_but_job_limit(self):
        fake = self.many()
        r = fake.report(1)
        t = r["targets"][0]
        stats = t["statistics"]
        self.assertEqual(stats["observed_runs"], 105)
        self.assertTrue(stats["run_history_complete"])
        self.assertFalse(stats["job_statistics_complete"])
        self.assertGreater(stats["target_job_unknown"], 0)
        self.assertLess(stats["target_job_success_observed"], 105)
        self.assertLessEqual(t["api_calls"], s.DETAIL_CALLS)
        self.assertTrue(any("page=2" in req.full_url for req, _ in fake.requests))

    def test_history_page_duplicate_change_partial(self):
        fake = self.many()
        def override(url, path, q, count):
            if path.endswith("/runs") and q["page"] == "2":
                rows = list(reversed(fake.rows[P9.workflow_id][:5]))
                return Response(url, dict(total_count=105, workflow_runs=rows))
        fake.override = override
        t = fake.report(1)["targets"][0]
        self.assertFalse(t["statistics"]["run_history_complete"])
        self.assertIn("history_changed", t["diagnostics"])
        self.assertIsNone(t["statistics"]["max_observed_interval_seconds"])

    def test_incomplete_pagination_reported(self):
        fake = Fake()
        raw = run()
        def override(url, path, q, count):
            if path == s.workflow_path(P9) + "/runs":
                return Response(url, dict(total_count=2, workflow_runs=[raw]))
        fake.override = override
        t = fake.report(1)["targets"][0]
        self.assertFalse(t["statistics"]["run_history_complete"])
        self.assertIn("history_incomplete", t["diagnostics"])

    def test_first_page_recheck_movement_partial(self):
        fake = self.many()
        seen_first = 0
        original = fake.override
        def override(url, path, q, count):
            nonlocal seen_first
            if (path == s.workflow_path(P9) + "/runs"
                    and q["page"] == "1" and q["per_page"] == "100"):
                seen_first += 1
                if seen_first == 2:
                    rows = list(fake.rows[P9.workflow_id][:100])
                    rows[0] = dict(rows[0], run_attempt=2)
                    params = dict(q, page="2")
                    return Response(url, dict(total_count=105, workflow_runs=rows),
                                    {"Link": f'<{s.BASE}{path}?{urlencode(params)}>; rel="next"'})
            return original(url, path, q, count) if original else None
        fake.override = override
        t = fake.report(1)["targets"][0]
        self.assertIn("history_changed", t["diagnostics"])
        self.assertFalse(t["statistics"]["run_history_complete"])

    def test_30_day_page_limit(self):
        fake = Fake()
        for target in s.TARGETS:
            for i in range(21):
                raw = run(target, ident=target.workflow_id * 100+i,
                          created=at(minutes=i+1))
                fake.add(target, raw, job(raw, target))
        r = fake.report(30)
        for t in r["targets"]:
            self.assertIn("page_limit", t["diagnostics"])
            self.assertFalse(t["statistics"]["run_history_complete"])
            self.assertFalse(t["statistics"]["job_statistics_complete"])
        self.assertLessEqual(r["api_calls"], 2 * s.DETAIL_CALLS)

    def test_1000_search_cap(self):
        fake = self.many(21)
        def override(url, path, q, count):
            if path == s.workflow_path(P9) + "/runs" and q["per_page"] == "100":
                return Response(url, dict(total_count=1001, workflow_runs=[]))
        fake.override = override
        t = fake.report(1)["targets"][0]
        self.assertIn("search_limit", t["diagnostics"])
        self.assertFalse(t["statistics"]["run_history_complete"])

    def test_cross_list_attempt_change(self):
        fake = self.normal()
        old = fake.rows[P9.workflow_id][0]
        def override(url, path, q, count):
            if path == s.workflow_path(P9) + "/runs" and "event" not in q:
                return Response(url, dict(total_count=1, workflow_runs=[dict(old, run_attempt=2)]))
        fake.jobs[(old["id"], 2)] = [dict(job(old), run_attempt=2)]
        fake.override = override
        t = fake.report()["targets"][0]
        self.assertIn("history_changed", t["diagnostics"])
        self.assertEqual(t["gap_state"], "unknown")
        self.assertTrue(t["schedule_success"]["newer_unconfirmed"])

    def test_cross_list_missing_in_complete_coverage(self):
        for missing in ("any", "schedule"):
            with self.subTest(missing=missing):
                fake = self.normal()
                def override(url, path, q, count):
                    if path == s.workflow_path(P9) + "/runs":
                        selected = ("schedule" if "event" in q else "any")
                        if selected == missing:
                            return Response(url, dict(total_count=0, workflow_runs=[]))
                fake.override = override
                t = fake.report()["targets"][0]
                self.assertIn("history_changed", t["diagnostics"])
                self.assertEqual(t["gap_state"], "unknown")
                self.assertTrue(t["schedule_success"]["newer_unconfirmed"])
                self.assertTrue(t["any_success"]["newer_unconfirmed"])

    def test_cross_list_inconsistency_cannot_be_complete_detail(self):
        fake = self.normal()
        def override(url, path, q, count):
            if path == s.workflow_path(P9) + "/runs" and "event" not in q:
                return Response(url, dict(total_count=0, workflow_runs=[]))
        fake.override = override
        r = fake.report(7)
        t = r["targets"][0]
        stats = t["statistics"]
        self.assertEqual(stats["source"], "partial_quick_snapshot")
        self.assertFalse(stats["run_history_complete"])
        self.assertFalse(stats["job_statistics_complete"])
        self.assertIsNone(stats["max_observed_interval_seconds"])
        self.assertTrue(r["partial"])
        self.assertIn("history_changed", t["diagnostics"])
        self.assertFalse(any("/runs?" in req.full_url and "per_page=100" in req.full_url
                             for req, _ in fake.requests))

    def test_cross_list_missing_inside_partial_coverage(self):
        # 最新20件に収まるはずのschedule runが別一覧に欠落。
        sched = s.History([s.Run(1, 1, "schedule", at(minutes=5), "completed", "success")])
        anywake = s.History([s.Run(2, 1, "issue_comment", at(minutes=10), "completed", "success")])
        self.assertTrue(s.cross_history_changed(sched, anywake))
        # 古いschedule runは最新20件の外でも矛盾ではない。
        old = s.History([s.Run(1, 1, "schedule", at(minutes=20), "completed", "success")])
        self.assertFalse(s.cross_history_changed(old, anywake))
        # 秒内の並び順が不明な境界も、完全一覧でない限り判定しない。
        same = s.History([s.Run(1, 1, "schedule", at(minutes=10), "completed", "success")])
        self.assertFalse(s.cross_history_changed(same, anywake))

    def boundary_history(self, target=P9):
        fake = Fake()
        for i in range(21):
            raw = run(target, ident=300-i, created=at(hours=24+i) if i else at(minutes=80))
            fake.add(target, raw, job(raw, target))
        return fake

    def assert_history_unconfirmed(self, report, target=P9):
        self.assertTrue(report["partial"])
        info = report["targets"][s.TARGETS.index(target)]
        self.assertIn("history_changed", info["diagnostics"])
        self.assertEqual(info["gap_state"], "unknown")
        self.assertIsNone(info["schedule_age_seconds"])
        self.assertFalse(info["schedule_history_complete"])
        self.assertFalse(info["any_history_complete"])
        for key in ("schedule_success", "any_success"):
            self.assertTrue(info[key]["newer_unconfirmed"])
            self.assertFalse(info[key]["exhaustive"])
        stats = info.get("statistics")
        if stats is not None:
            self.assertFalse(stats["run_history_complete"])
            self.assertFalse(stats["job_statistics_complete"])
            self.assertIsNone(stats["max_observed_interval_seconds"])
        return info

    def test_r8_detail_only_newer_run_inside_quick_frontier(self):
        for target in s.TARGETS:
            with self.subTest(target=target.name):
                fake = self.boundary_history(target)
                def override(url, path, q, n):
                    if path == s.workflow_path(target) + "/runs" and n == 3:
                        raw = run(target, ident=301, created=at(minutes=5))
                        fake.add(target, raw, job(raw, target))
                fake.override = override
                report = fake.report(1)
                info = self.assert_history_unconfirmed(report, target)
                self.assertEqual(info["schedule_run"]["run_id"], 300)
                self.assertEqual(info["statistics"]["observed_runs"], 2)
                # 矛盾検出に追加GETは不要。元の一覧と候補は合成しない。
                self.assertLessEqual(info["api_calls"], 7)
                self.assertNotEqual(info["schedule_success"]["run"]["run_id"], 301)
                self.assertNotEqual(info["any_success"]["run"]["run_id"], 301)

    def test_r8_quick_only_run_disappears(self):
        fake = self.boundary_history()
        def override(url, path, q, n):
            if path == s.workflow_path(P9) + "/runs" and n == 3:
                fake.rows[P9.workflow_id].pop(0)
        fake.override = override
        info = self.assert_history_unconfirmed(fake.report(1))
        self.assertEqual(info["schedule_run"]["run_id"], 300)
        self.assertEqual(info["statistics"]["observed_runs"], 0)

    def test_r8_detail_changes_attempt_status_conclusion(self):
        for patch_fields in ({"run_attempt": 2}, {"status": "in_progress", "conclusion": None},
                             {"conclusion": "failure"}):
            with self.subTest(change=patch_fields):
                fake = self.boundary_history()
                def override(url, path, q, n):
                    if path == s.workflow_path(P9) + "/runs" and n == 3:
                        raw = fake.rows[P9.workflow_id][0]
                        raw.update(patch_fields)
                        fake.jobs[(raw["id"], raw["run_attempt"])] = [job(raw)]
                fake.override = override
                info = self.assert_history_unconfirmed(fake.report(1))
                self.assertEqual(info["statistics"]["observed_runs"], 1)
                # quickの成功観測は候補として維持するが、その最新性は未確定。
                self.assertEqual(info["schedule_success"]["run"]["run_attempt"], 1)

    def test_r8_detail_against_anywake_at_equal_second_boundary(self):
        # quick scheduleと任意起動一覧では20件目の同秒runを別々に観測。
        # detailには両方が入るが、任意起動側でのみ観測したIDのattemptが変化。
        fake = Fake()
        when = at(minutes=80)
        for i in range(21):
            raw = run(ident=300-i, created=when)
            fake.add(P9, raw, job(raw))
        def override(url, path, q, n):
            if path != s.workflow_path(P9) + "/runs":
                return None
            if n == 2:
                rows = sorted(fake.rows[P9.workflow_id], key=lambda r: r["id"], reverse=True)
                params = dict(q, page="2")
                return Response(url, dict(total_count=21, workflow_runs=rows[:-2] + rows[-1:]),
                                {"Link": f'<{s.BASE}{path}?{urlencode(params)}>; rel="next"'})
            if n == 3:
                raw = fake.rows[P9.workflow_id][-1]
                raw["run_attempt"] = 2
                fake.jobs[(raw["id"], 2)] = [job(raw)]
        fake.override = override
        self.assert_history_unconfirmed(fake.report(1))

    def test_r8_equal_second_twentieth_boundary_is_not_missing(self):
        fake = Fake()
        when = at(minutes=80)
        for i in range(21):
            raw = run(ident=300-i, created=when)
            fake.add(P9, raw, job(raw))
        # 21件目が同秒の境界に収まる。片方が完全でなければ欠落と断定しない。
        r = fake.report(1)
        info = r["targets"][0]
        self.assertNotIn("history_changed", info["diagnostics"])
        self.assertEqual(info["gap_state"], "caution")
        self.assertTrue(info["statistics"]["run_history_complete"])
        self.assertEqual(info["statistics"]["observed_runs"], 21)
        # 同じ条件で同秒より新しいrunが抜けているなら矛盾。
        fake = self.boundary_history()
        def override(url, path, q, n):
            if path == s.workflow_path(P9) + "/runs" and n == 3:
                # detail期間内・quick境界より新しい。
                raw = run(ident=301, created=at(hours=23))
                fake.add(P9, raw, job(raw))
        fake.override = override
        self.assert_history_unconfirmed(fake.report(1))

    def test_r8_detail_period_and_old_rows_not_false_positive(self):
        fake = self.boundary_history()
        info = fake.report(1)["targets"][0]
        self.assertNotIn("history_changed", info["diagnostics"])
        self.assertTrue(info["statistics"]["run_history_complete"])
        self.assertEqual(info["statistics"]["observed_runs"], 1)
        # 古いrunが追加されたがquickの観測範囲外、詳細期間内の場合は正常。
        fake = self.boundary_history()
        def override(url, path, q, n):
            if path == s.workflow_path(P9) + "/runs" and n == 3:
                raw = run(ident=301, created=at(hours=45))
                fake.add(P9, raw, job(raw))
        fake.override = override
        info = fake.report(3)["targets"][0]
        self.assertNotIn("history_changed", info["diagnostics"])
        self.assertEqual(info["statistics"]["observed_runs"], 22)
        self.assertTrue(info["statistics"]["run_history_complete"])
        # 期間外にあるquickの古いIDはdetail欠落と扱わない。
        self.assertEqual(info["gap_state"], "caution")

    def test_r8_detail_pagination_change_invalidates_latest_fields(self):
        fake = self.many()
        def override(url, path, q, count):
            if path == s.workflow_path(P9) + "/runs" and q["page"] == "2":
                raw = run(ident=999, created=at(minutes=1))
                fake.add(P9, raw, job(raw))
        fake.override = override
        self.assert_history_unconfirmed(fake.report(1))

    def test_r8_cli_consistent_on_detail_conflict(self):
        fake = self.boundary_history()
        def override(url, path, q, n):
            if path == s.workflow_path(P9) + "/runs" and n == 3:
                raw = run(ident=301, created=at(minutes=5))
                fake.add(P9, raw, job(raw))
        fake.override = override
        report = fake.report(1)
        self.assert_history_unconfirmed(report)
        for args in (["--days", "1"], ["--days", "1", "--json"]):
            with patch.object(s, "observe", return_value=report), patch("sys.stdout", new_callable=StringIO) as out:
                self.assertEqual(s.main(args), 1)
                if "--json" in args:
                    self.assert_history_unconfirmed(json.loads(out.getvalue()))
                else:
                    rendered = out.getvalue()
                    self.assertIn("不明（観測不完全）", rendered)
                    self.assertIn("履歴不一致", rendered)
                    self.assertIn("一部のみ", rendered)
                    self.assertIn("より新しいrun等が未確認", rendered)

    def test_unknown_run_state_even_with_job_success_is_partial(self):
        for status, conclusion in (("other", "success"), ("completed", "other")):
            with self.subTest(status=status, conclusion=conclusion):
                fake = Fake()
                raw = run(status=status, conclusion=conclusion)
                fake.add(P9, raw, job(raw))
                report = fake.report()
                t = report["targets"][0]
                self.assertTrue(report["partial"])
                self.assertIn("run_state_unknown", t["diagnostics"])
                self.assertTrue(t["schedule_success"]["newer_unconfirmed"])
                self.assertEqual(t["gap_state"], "unknown")

    def test_foreign_run_rejected(self):
        fake = Fake()
        raw = run()
        raw["workflow_id"] = P6.workflow_id
        fake.add(P9, raw, job(raw))
        t = fake.report()["targets"][0]
        self.assertIn("run_identity", t["diagnostics"])

    def test_invalid_pagination_refuses_unverified_link(self):
        path = s.workflow_path(P9) + "/runs"
        params = {"page": "1", "per_page": "100", "branch": "main"}
        canonical = s.BASE + path + "?" + urlencode(dict(params, page="2"))
        alias = canonical.replace(s.PREFIX, s.REPO_ALIAS)
        self.assertTrue(s.has_next(f'<{canonical}>; rel="next"', path, params, 1))
        self.assertTrue(s.has_next(f'<{alias}>; rel="next"', path, params, 1))
        for invalid in (
            canonical.replace(s.HOST, "other.example"), canonical.replace("https:", "http:"),
            canonical.replace(s.HOST, "user@" + s.HOST),
            canonical.replace(s.HOST, s.HOST + ":443"),
            canonical.replace("page=2", "page=1"),
            canonical.replace("branch=main", "branch=side"),
            canonical + "&page=2", canonical + "#fragment",
            canonical.replace(str(P9.workflow_id), str(P6.workflow_id)),
        ):
            with self.subTest(invalid=invalid):
                with self.assertRaisesRegex(s.ObservationError, "invalid_pagination"):
                    s.has_next(f'<{invalid}>; rel="next"', path, params, 1)
        duplicate = f'<{canonical}>; rel="next", <{canonical}>; rel="next"'
        with self.assertRaises(s.ObservationError):
            s.has_next(duplicate, path, params, 1)

    def test_pagination_external_not_fetched(self):
        fake = Fake()
        def override(url, path, q, count):
            if path == s.workflow_path(P9) + "/runs":
                return Response(url, dict(total_count=1, workflow_runs=[run()]),
                                {"Link": '<https://other.example/follow>; rel="next"'})
        fake.override = override
        t = fake.report()["targets"][0]
        self.assertIn("invalid_pagination", t["diagnostics"])
        self.assertFalse(any("other.example" in r.full_url for r, _ in fake.requests))

    def test_wrong_endpoint_rejected_without_request(self):
        api = Fake().api()
        for path in ("https://other.example", "/repos/other/repo/actions/workflows/123",
                     s.PREFIX + "/issues"):
            with self.assertRaisesRegex(s.ObservationError, "invalid_endpoint"):
                api.get(P9, path)
        self.assertEqual(sum(api.calls.values()), 0)

    def test_proxy_credentials_not_used(self):
        with patch.object(s, "getproxies", return_value={
                "https": "http://hidden:secret@example.com:80",
                "http": "http://proxy.example:80",
                "no": "ignore"}), patch.object(s, "build_opener") as build:
            s.public_opener()
        proxy_handler, redirect_handler = build.call_args.args
        self.assertEqual(proxy_handler.proxies, {"http": "http://proxy.example:80"})
        self.assertIsInstance(redirect_handler, s.NoRedirect)
        self.assertIsNone(redirect_handler.redirect_request(None, None, 302, "", {},
                                                             "https://other.example"))

    def test_redirect_rejected_without_body(self):
        fake = Fake()
        def override(url, path, q, count):
            raise HTTPError(url, 302, "secret text", {"Location": "https://other.example"},
                            BytesIO(b"secret body"))
        fake.override = override
        r = fake.report()
        self.assertIn("redirect_or_status", r["targets"][0]["diagnostics"])
        self.assertNotIn("secret", s.render(r))
        self.assertFalse(any("other.example" in r.full_url for r, _ in fake.requests))

    def test_mislabeled_response_url(self):
        fake = Fake()
        fake.override = lambda *args: Response("https://other.example", {})
        r = fake.report()
        self.assertIn("redirect_or_status", r["targets"][0]["diagnostics"])

    def test_http_error_codes_and_no_raw_log(self):
        for http_code, diagnostic in ((401, "http_401"), (403, "http_403"),
                                      (404, "http_404"), (500, "server_error"),
                                      (503, "server_error")):
            with self.subTest(http_code=http_code):
                fake = Fake()
                def override(url, path, q, count):
                    raise HTTPError(url, http_code, "secret headers",
                                    {}, BytesIO(b"secret private body"))
                fake.override = override
                result = fake.report()
                self.assertIn(diagnostic, result["targets"][0]["diagnostics"])
                self.assertNotIn("secret", s.render(result) + json.dumps(result))

    def test_rate_limit_global_stop_and_retry_after(self):
        for http_code, headers in ((429, {"Retry-After": "120"}),
                                   (403, {"X-RateLimit-Remaining": "0", "Retry-After": "120"}),
                                   (503, {"Retry-After": "120"})):
            with self.subTest(http_code=http_code):
                fake = Fake()
                def override(url, path, q, count):
                    raise HTTPError(url, http_code, "private", headers, BytesIO(b"secret body"))
                fake.override = override
                result = fake.report()
                self.assertEqual(result["api_calls"], 1)
                self.assertEqual(result["retry_after_seconds"], 120)
                self.assertTrue(result["partial"])

    def test_rate_limit_header_success_then_halt(self):
        fake = Fake()
        fake.override = lambda url, path, q, count: Response(
            url, dict(id=P9.workflow_id, path=P9.path, state="active",
                      created_at="2026-12-20T00:00:00Z"),
            {"X-RateLimit-Remaining": "0"})
        r = fake.report()
        self.assertEqual(r["api_calls"], 1)
        self.assertIn("rate_limit", r["targets"][0]["diagnostics"])

    def test_retry_after_date(self):
        self.assertEqual(s.retry_after({"Retry-After": "Tue, 29 Dec 2026 03:02:00 GMT"}, NOW), 120)
        self.assertIsNone(s.retry_after({"Retry-After": "not a date"}, NOW))

    def test_timeout_and_network_errors(self):
        for exc, code in ((TimeoutError("secret"), "timeout"),
                          (URLError(TimeoutError("secret")), "timeout"),
                          (URLError("secret"), "network_error"),
                          (OSError("secret"), "network_error"),
                          (IncompleteRead(b"secret"), "network_error")):
            with self.subTest(code=code):
                fake = Fake()
                def override(*args):
                    raise exc
                fake.override = override
                r = fake.report()
                self.assertIn(code, r["targets"][0]["diagnostics"])
                self.assertNotIn("secret", s.render(r))

    def test_invalid_json_and_duplicates(self):
        for raw in (b"not-json", b'{"id":1,"id":2}', b'{"id":NaN}', b"[]", b"\xff"):
            with self.subTest(raw=raw):
                fake = Fake()
                fake.override = lambda url, *args: Response(url, {}, raw=raw)
                self.assertIn("invalid_json", fake.report()["targets"][0]["diagnostics"])

    def test_bad_time_and_untrusted_values_not_logged(self):
        fake = Fake()
        raw = run()
        fake.add(P9, raw, dict(job(raw), completed_at="private secret"))
        t = fake.report()["targets"][0]
        self.assertIn("invalid_time", t["diagnostics"])
        self.assertIsNone(t["schedule_success"]["job"])
        self.assertNotIn("private secret", json.dumps(t))
        for bad in ("2026-12-29T03:00:00+09:00", "2026-02-30T00:00:00Z", "secret"):
            with self.assertRaisesRegex(s.ObservationError, "invalid_time"):
                s.timestamp(bad)

    def test_time_budget_exceeded_before_request(self):
        fake = Fake()
        api = s.PublicAPI(opener=fake, clock=lambda: 0)
        api.deadline = -1
        with self.assertRaisesRegex(s.ObservationError, "time_limit"):
            api.get(P9, s.workflow_path(P9))
        self.assertEqual(sum(api.calls.values()), 0)

    def test_quick_limit_for_unconfirmed_jobs(self):
        fake = Fake()
        for target in s.TARGETS:
            for i in range(20):
                raw = run(target, ident=target.workflow_id * 100 + i,
                          created=at(minutes=i + 1))
                fake.add(target, raw)  # target job未取得
        result = fake.report()
        self.assertTrue(result["partial"])
        self.assertLessEqual(result["api_calls"], s.QUICK_CALLS * 2)
        for t in result["targets"]:
            self.assertIsNone(t["schedule_success"]["job"])
            self.assertIn("call_limit", t["diagnostics"])

    def r9_fixture(self, target=P9, skips=8):
        """本人の観測と同様に定期5件、任意起動成功2件、連続SKIP。"""
        fake = Fake()
        for t, newest, states in (
            (P9, 52436770283, ("success", "success", "skipped", "success", "skipped")),
            (P6, 62436770283, ("success", "success", "success", "success", "skipped")),
        ):
            for index, conclusion in enumerate(states):
                raw = run(t, newest-index, created=at(hours=4+index*7),
                          conclusion=conclusion)
                fake.add(t, raw, job(raw, t, conclusion=conclusion))
        offset = 10000000000 if target == P6 else 0
        recent, previous = 52447276016 + offset, 52446579122 + offset
        for ident, minutes in ((recent, 90), (previous, 100)):
            raw = run(target, ident, event="workflow_dispatch", created=at(minutes=minutes))
            fake.add(target, raw, job(raw, target))
        for index in range(skips):
            raw = run(target, 52474730879+offset-index,
                      event="issue_comment" if target == P9 else "workflow_dispatch",
                      created=at(minutes=index+1), conclusion="skipped")
            fake.add(target, raw, job(raw, target, conclusion="skipped"))
        return fake, recent, previous

    def test_r9_owner_eight_skipped_normal_detail_and_cli(self):
        for days, expected in ((None, 17), (7, 25)):
            with self.subTest(days=days):
                fake, recent, _ = self.r9_fixture()
                report = fake.report(days)
                info = report["targets"][0]
                self.assertEqual(report["api_calls"], expected)
                self.assertFalse(report["partial"])
                self.assertEqual(info["schedule_success"]["run"]["run_id"], 52436770283)
                self.assertEqual(info["any_run"]["run_id"], 52474730879)
                self.assertEqual(info["any_job"]["state"], "skipped")
                self.assertEqual(info["any_success"]["run"]["run_id"], recent)
                self.assertFalse(info["any_success"]["newer_unconfirmed"])
                self.assertEqual(info["diagnostics"], [])
                if days:
                    self.assertEqual(info["statistics"]["target_job_success_observed"], 3)
                    self.assertEqual(info["statistics"]["target_job_unknown"], 0)
                    self.assertTrue(info["statistics"]["job_statistics_complete"])
                # 対象jobはrun結論ではなく明示GET。最新・候補・より新しい8件。
                jobs = [request.full_url for request, _ in fake.requests if "/jobs?" in request.full_url]
                for ident in range(52474730879-7, 52474730879+1):
                    self.assertEqual(sum(f"/runs/{ident}/" in url for url in jobs), 1)
                self.assertEqual(sum(f"/runs/{recent}/" in url for url in jobs), 1)
                self.assertLess(next(i for i, url in enumerate(jobs) if f"/runs/{recent}/" in url),
                                next(i for i, url in enumerate(jobs) if "/runs/52474730878/" in url))
                for as_json in (False, True):
                    args = (["--days", str(days)] if days else []) + (["--json"] if as_json else [])
                    with patch.object(s, "observe", return_value=report), patch("sys.stdout", new_callable=StringIO) as out:
                        self.assertEqual(s.main(args), 0)
                        if as_json:
                            self.assertEqual(json.loads(out.getvalue())["targets"][0]["any_success"]["run"]["run_id"], recent)
                        else:
                            self.assertIn(f"run {recent}", out.getvalue())
                            self.assertNotIn("API呼出上限", out.getvalue())

    def test_r9_skip_lengths_both_targets_and_modes(self):
        for target in s.TARGETS:
            for days in (None, 7):
                for skips in (0, 1, 5, 8, 10, 19, 20, 25):
                    with self.subTest(target=target.name, days=days, skips=skips):
                        fake, recent, _ = self.r9_fixture(target, skips)
                        report = fake.report(days)
                        info = report["targets"][s.TARGETS.index(target)]
                        all_limit = s.DETAIL_CALLS if days else s.QUICK_CALLS
                        self.assertLessEqual(info["api_calls"], all_limit)
                        self.assertLessEqual(report["api_calls"], 2*all_limit)
                        if skips < s.QUICK_ROWS:
                            self.assertEqual(info["any_success"]["run"]["run_id"], recent)
                        else:
                            self.assertIsNone(info["any_success"]["run"])
                        proven = skips <= (12 if days else 8)
                        self.assertEqual(info["any_success"]["newer_unconfirmed"], not proven)
                        self.assertEqual(report["partial"], not proven)
                        if not proven:
                            self.assertIn("call_limit", info["diagnostics"])
                            # 履歴範囲外の候補を推測していない。
                            self.assertFalse(info["any_success"]["exhaustive"])

    def test_r9_success_hint_requires_attempt_job_success(self):
        for missing in ("skipped", "failure", "unknown", "attempt_mismatch"):
            with self.subTest(missing=missing):
                f, recent, previous = self.r9_fixture(skips=5)
                raw = next(r for r in f.rows[P9.workflow_id] if r["id"] == recent)
                if missing == "unknown":
                    f.jobs[(recent, 1)] = []
                elif missing == "attempt_mismatch":
                    f.jobs[(recent, 1)] = [dict(job(raw), run_attempt=2)]
                else:
                    f.jobs[(recent, 1)] = [job(raw, conclusion=missing)]
                r = f.report()
                t = r["targets"][0]
                self.assertEqual(t["any_success"]["run"]["run_id"], previous)
                self.assertEqual(t["any_success"]["newer_unconfirmed"], missing in ("unknown", "attempt_mismatch"))
                self.assertEqual(r["partial"], missing in ("unknown", "attempt_mismatch"))

    def test_r9_never_infer_skip_failure_cancelled_target_job(self):
        for conclusion in ("skipped", "failure", "cancelled"):
            with self.subTest(conclusion=conclusion):
                f, recent, _ = self.r9_fixture(skips=5)
                # run全体は非成功だが、最新でない2番目の対象jobは成功。
                raw = next(r for r in f.rows[P9.workflow_id] if r["id"] == 52474730878)
                raw["conclusion"] = conclusion
                f.jobs[(raw["id"], 1)] = [job(raw)]
                r = f.report()
                t = r["targets"][0]
                self.assertEqual(t["any_success"]["run"]["run_id"], raw["id"])
                self.assertFalse(t["any_success"]["newer_unconfirmed"])
                self.assertFalse(r["partial"])

    def test_r9_queued_in_progress_latest_verified(self):
        for status in ("queued", "in_progress"):
            with self.subTest(status=status):
                f, recent, _ = self.r9_fixture(skips=1)
                raw = next(r for r in f.rows[P9.workflow_id] if r["id"] == 52474730879)
                raw.update(status=status, conclusion=None)
                f.jobs[(raw["id"], 1)] = [job(raw, status=status, conclusion=None)]
                r = f.report()
                self.assertFalse(r["partial"])
                self.assertEqual(r["targets"][0]["any_job"]["state"], status)
                self.assertEqual(r["targets"][0]["any_success"]["run"]["run_id"], recent)

    def test_r9_shared_candidate_fetched_once_per_attempt(self):
        f = Fake()
        old = run(ident=99, created=at(hours=3), attempt=2)
        f.add(P9, old, job(old))
        for i in range(8):
            r = run(ident=200+i, created=at(minutes=i+1), conclusion="skipped")
            f.add(P9, r, job(r, conclusion="skipped"))
        info = f.report()["targets"][0]
        self.assertEqual(info["schedule_success"]["run"]["run_attempt"], 2)
        self.assertEqual(info["any_success"]["run"]["run_id"], 99)
        self.assertFalse(info["any_success"]["newer_unconfirmed"])
        self.assertEqual(sum("/runs/99/attempts/2/jobs" in request.full_url
                             for request, _ in f.requests), 1)

    def test_r9_403_429_and_network_failure_not_hidden_by_candidate_success(self):
        for reason, diagnostic in ((403, "http_403"), (429, "rate_limit"), (None, "network_error")):
            with self.subTest(reason=reason):
                f, recent, _ = self.r9_fixture(skips=5)
                path = f"{s.PREFIX}/actions/runs/52474730878/attempts/1/jobs"
                calls = 0
                def override(url, seen_path, q, count):
                    nonlocal calls
                    if seen_path == path:
                        calls += 1
                        if reason is None:
                            raise URLError("secret")
                        raise HTTPError(url, reason, "secret", {}, BytesIO(b"private"))
                f.override = override
                r = f.report()
                t = r["targets"][0]
                self.assertEqual(t["any_success"]["run"]["run_id"], recent)
                self.assertTrue(t["any_success"]["newer_unconfirmed"])
                self.assertTrue(r["partial"])
                self.assertIn(diagnostic, t["diagnostics"])
                self.assertEqual(calls, 1)
                rendered = s.render(r)
                self.assertNotIn("secret", rendered)
                if reason == 429:
                    self.assertIn("GitHub側レート制限", rendered)
                    self.assertNotIn("CLI内API呼出上限", rendered)
                    self.assertEqual(r["targets"][1]["api_calls"], 0)

    def test_r9_budget_diagnostics_partial_json(self):
        for days in (None, 7):
            f, recent, _ = self.r9_fixture(skips=19)
            r = f.report(days)
            self.assertTrue(r["partial"])
            self.assertTrue(r["targets"][0]["any_success"]["newer_unconfirmed"])
            self.assertEqual(r["targets"][0]["any_success"]["run"]["run_id"], recent)
            self.assertIn("CLI内API呼出上限", s.render(r))
            self.assertIn("より新しいrun等が未確認", s.render(r))
            for as_json in (False, True):
                args = (["--days", str(days)] if days else []) + (["--json"] if as_json else [])
                with patch.object(s, "observe", return_value=r), patch("sys.stdout", new_callable=StringIO) as out:
                    self.assertEqual(s.main(args), 1)
                    if as_json:
                        self.assertTrue(json.loads(out.getvalue())["targets"][0]["any_success"]["newer_unconfirmed"])

    def r10_fixture(self, target=P9, skips=8, error=None):
        """独立レビューA/B。run作成順と対象job終了順を逆転させる。"""
        fake, recent, previous = self.r9_fixture(target=target, skips=skips)
        offset = 10000000000 if target == P6 else 0
        second = next(r for r in fake.rows[target.workflow_id]
                      if r["id"] == 52474730878 + offset)
        second["conclusion"] = "failure"
        fake.jobs[(second["id"], 1)] = [job(second, target)]
        selected = recent if error is None else previous
        raw = next(r for r in fake.rows[target.workflow_id] if r["id"] == selected)
        fake.jobs[(selected, 1)] = [job(raw, target, completed=NOW-timedelta(seconds=10))]
        if error is not None:
            path = f"{s.PREFIX}/actions/runs/{recent}/attempts/1/jobs"
            def override(url, seen_path, q, count):
                if seen_path == path:
                    if error == "network":
                        raise URLError("secret")
                    raise HTTPError(url, error, "secret", {}, BytesIO(b"private"))
            fake.override = override
        return fake, recent, previous

    @staticmethod
    def fetched(fake, ident, attempt=1):
        return sum(f"/runs/{ident}/attempts/{attempt}/jobs" in request.full_url
                   for request, _ in fake.requests)

    def test_r10_independent_a_verify_selected_older_prefix(self):
        for target in s.TARGETS:
            offset = 10000000000 if target == P6 else 0
            for days, expected in ((None, 17), (7, 25)):
                with self.subTest(target=target.name, days=days):
                    fake, recent, _ = self.r10_fixture(target)
                    report = fake.report(days)
                    info = report["targets"][s.TARGETS.index(target)]
                    self.assertEqual(report["api_calls"], expected)
                    self.assertEqual(info["any_success"]["run"]["run_id"], recent)
                    self.assertEqual(info["any_success"]["job"]["completed_at"],
                                     s.utc_text(NOW-timedelta(seconds=10)))
                    self.assertFalse(info["any_success"]["newer_unconfirmed"])
                    self.assertFalse(info["any_success"]["exhaustive"])
                    self.assertFalse(report["partial"])
                    self.assertEqual(info["diagnostics"], [])
                    # 2番目のfailure runの対象job成功で中間6件を省略しない。
                    for ident in range(52474730872+offset, 52474730880+offset):
                        self.assertEqual(self.fetched(fake, ident), 1)
                    self.assertEqual(self.fetched(fake, recent), 1)
                    for as_json in (False, True):
                        args = (["--days", str(days)] if days else []) + (["--json"] if as_json else [])
                        with patch.object(s, "observe", return_value=report), patch("sys.stdout", new_callable=StringIO) as out:
                            self.assertEqual(s.main(args), 0)
                            if as_json:
                                v = json.loads(out.getvalue())["targets"][s.TARGETS.index(target)]
                                self.assertEqual(v["any_success"], info["any_success"])
                            else:
                                self.assertIn(f"run {recent}", out.getvalue())
                                self.assertNotIn("より新しいrun等が未確認", out.getvalue())

    def test_r10_independent_b_403_retained_after_candidate_change(self):
        for target in s.TARGETS:
            for days, expected in ((None, 17), (7, 26)):
                with self.subTest(target=target.name, days=days):
                    fake, recent, previous = self.r10_fixture(target, error=403)
                    report = fake.report(days)
                    info = report["targets"][s.TARGETS.index(target)]
                    self.assertEqual(report["api_calls"], expected)
                    self.assertEqual(info["any_success"]["run"]["run_id"], previous)
                    self.assertTrue(info["any_success"]["newer_unconfirmed"])
                    self.assertTrue(report["partial"])
                    self.assertIn("http_403", info["diagnostics"])
                    self.assertEqual("call_limit" in info["diagnostics"], days is None)
                    self.assertEqual(self.fetched(fake, recent), 1)
                    self.assertNotIn("secret", s.render(report) + json.dumps(report))
                    for as_json in (False, True):
                        args = (["--days", str(days)] if days else []) + (["--json"] if as_json else [])
                        with patch.object(s, "observe", return_value=report), patch("sys.stdout", new_callable=StringIO) as out:
                            self.assertEqual(s.main(args), 1)
                            if as_json:
                                value = json.loads(out.getvalue())
                                self.assertTrue(value["partial"])
                                self.assertEqual(value["targets"][s.TARGETS.index(target)]["any_success"],
                                                 info["any_success"])
                            else:
                                self.assertIn("HTTP 403", out.getvalue())
                                self.assertIn("より新しいrun等が未確認", out.getvalue())

    def test_r10_unqueried_newer_than_delayed_candidate_stays_partial(self):
        for target in s.TARGETS:
            for days in (None, 7):
                with self.subTest(target=target.name, days=days):
                    fake, recent, _ = self.r10_fixture(target, skips=19)
                    report = fake.report(days)
                    info = report["targets"][s.TARGETS.index(target)]
                    self.assertEqual(info["any_success"]["run"]["run_id"], recent)
                    self.assertTrue(info["any_success"]["newer_unconfirmed"])
                    self.assertFalse(info["any_success"]["exhaustive"])
                    self.assertTrue(report["partial"])
                    self.assertIn("call_limit", info["diagnostics"])
                    self.assertLessEqual(info["api_calls"], s.DETAIL_CALLS if days else s.QUICK_CALLS)

    def test_r10_observed_error_older_than_newly_selected_candidate_is_retained(self):
        for days in (None, 7):
            with self.subTest(days=days):
                f, recent, previous = self.r10_fixture(error=403)
                # より新しい別候補が終了時刻でも勝つ。先に確認した
                # 古い候補の403は最新性には影響しないが診断は保持する。
                raw = next(r for r in f.rows[P9.workflow_id] if r["id"] == 52474730878)
                f.jobs[(raw["id"], 1)] = [job(raw, completed=NOW-timedelta(seconds=1))]
                report = f.report(days);info = report["targets"][0]
                self.assertEqual(info["any_success"]["run"]["run_id"], raw["id"])
                self.assertFalse(info["any_success"]["newer_unconfirmed"])
                self.assertIn("http_403", info["diagnostics"])
                self.assertTrue(report["partial"])
                self.assertEqual(self.fetched(f, recent), 1)

    def test_r10_same_creation_second_all_ties_checked(self):
        for days in (None, 7):
            with self.subTest(days=days):
                f = Fake()
                when = at(minutes=40)
                for ident, conclusion, completed in (
                    (3, "success", NOW-timedelta(seconds=3)),
                    (2, "failure", NOW-timedelta(seconds=1)),
                    (1, "skipped", when+timedelta(seconds=5)),
                ):
                    raw = run(ident=ident, created=when, conclusion=conclusion)
                    f.add(P9, raw, job(raw, completed=completed,
                                        conclusion="success" if ident != 1 else "skipped"))
                report = f.report(days);info = report["targets"][0]
                self.assertEqual(info["any_success"]["run"]["run_id"], 2)
                self.assertFalse(info["any_success"]["newer_unconfirmed"])
                self.assertTrue(info["any_success"]["exhaustive"])
                self.assertFalse(report["partial"])
                self.assertEqual([self.fetched(f, ident) for ident in (1,2,3)], [1,1,1])

    def test_r10_same_creation_second_cutoff_keeps_uncertainty(self):
        # 20件目と同じ作成秒に未取得runが残る場合、短い上限で
        # 仮想的に同一条件を作り、既取得jobの成功は隠さない。
        f = Fake()
        when = at(minutes=30)
        for ident in (21,22,23):
            raw = run(ident=ident, created=when)
            f.add(P9, raw, job(raw))
        with patch.object(s, "QUICK_ROWS", 2):
            report = f.report()
        info = report["targets"][0]
        self.assertIsNotNone(info["any_success"]["run"])
        self.assertTrue(info["any_success"]["newer_unconfirmed"])
        self.assertFalse(info["any_success"]["exhaustive"])
        self.assertTrue(report["partial"])
        self.assertEqual(info["api_calls"], 5)

    def test_r10_detail_reselect_and_use_cache_for_new_required_prefix(self):
        for older_count in (0, 14):
            with self.subTest(older_count=older_count):
                f = Fake()
                raw = run(ident=11, created=at(minutes=10))
                f.add(P9, raw, job(raw))
                delayed = run(ident=12, created=at(minutes=50), attempt=2)
                f.add(P9, delayed, job(delayed, completed=NOW-timedelta(seconds=1)))
                latest = run(ident=13, event="workflow_dispatch", created=at(minutes=5))
                f.add(P9, latest, job(latest))
                mid = run(ident=14, event="issue_comment", created=at(minutes=20), conclusion="skipped")
                f.add(P9, mid, job(mid, conclusion="skipped"))
                for i in range(older_count):
                    old = run(ident=100+i, created=at(minutes=60+i))
                    f.add(P9, old, job(old))
                report = f.report(7);info = report["targets"][0]
                self.assertEqual(info["any_success"]["run"]["run_id"], 12)
                self.assertEqual(info["any_success"]["run"]["run_attempt"], 2)
                self.assertEqual(self.fetched(f, 12, 2), 1)
                self.assertEqual(self.fetched(f, 14), 0 if older_count else 1)
                self.assertEqual(info["any_success"]["newer_unconfirmed"], bool(older_count))
                self.assertEqual(report["partial"], bool(older_count))
                self.assertEqual("call_limit" in info["diagnostics"], bool(older_count))
                self.assertTrue(info["statistics"]["job_statistics_complete"])

    def test_r10_detail_job_failure_retained_after_reselection(self):
        for failed_minutes in (30, 60):
            with self.subTest(failed_minutes=failed_minutes):
                f = Fake()
                for ident, minutes, completed in (
                    (101, 10, at(minutes=9)),
                    (102, 50, NOW-timedelta(seconds=1)),
                    (103, failed_minutes, at(minutes=failed_minutes-1)),
                ):
                    raw = run(ident=ident, created=at(minutes=minutes))
                    f.add(P9, raw, job(raw, completed=completed))
                path = f"{s.PREFIX}/actions/runs/103/attempts/1/jobs"
                def override(url, seen_path, q, count):
                    if seen_path == path:
                        raise HTTPError(url, 403, "secret", {}, BytesIO(b"private"))
                f.override = override
                r = f.report(7);info = r["targets"][0]
                self.assertEqual(info["schedule_success"]["run"]["run_id"], 102)
                self.assertEqual(info["any_success"]["run"]["run_id"], 102)
                self.assertEqual(info["schedule_success"]["newer_unconfirmed"], failed_minutes < 50)
                self.assertEqual(info["any_success"]["newer_unconfirmed"], failed_minutes < 50)
                self.assertTrue(r["partial"])
                self.assertIn("http_403", info["diagnostics"])
                self.assertEqual(info["statistics"]["target_job_unknown"], 1)
                self.assertEqual(self.fetched(f, 103), 1)

    def test_r10_network_and_rate_errors_survive_candidate_selection(self):
        for error, diagnostic in ((429, "rate_limit"), ("network", "network_error")):
            for days in (None, 7):
                with self.subTest(error=error, days=days):
                    f, recent, _ = self.r10_fixture(error=error)
                    report = f.report(days);info = report["targets"][0]
                    self.assertTrue(report["partial"])
                    self.assertIn(diagnostic, info["diagnostics"])
                    self.assertTrue(info["any_success"]["newer_unconfirmed"])
                    self.assertEqual(self.fetched(f, recent), 1)
                    self.assertNotIn("secret", s.render(report) + json.dumps(report))
                    if error == 429:
                        self.assertEqual(report["targets"][1]["api_calls"], 0)

    def test_r10_time_limit_after_success_hint_not_hidden(self):
        for days in (None, 7):
            with self.subTest(days=days):
                f, recent, _ = self.r10_fixture()
                api = f.api(days is not None)
                path = f"{s.PREFIX}/actions/runs/52474730877/attempts/1/jobs"
                def override(url, seen_path, q, count):
                    if seen_path == path:
                        api.deadline = -1
                f.override = override
                report = s.observe(api=api, now=NOW, days=days)
                info = report["targets"][0]
                self.assertEqual(info["any_success"]["run"]["run_id"], recent)
                self.assertTrue(info["any_success"]["newer_unconfirmed"])
                self.assertTrue(report["partial"])
                self.assertIn("time_limit", info["diagnostics"])
                self.assertEqual(self.fetched(f, 52474730877), 1)
                self.assertEqual(report["targets"][1]["api_calls"], 0)

    def test_cli_json_and_exit_code(self):
        for detail in (None, 1):
            fake = self.normal()
            r = fake.report(detail)
            with patch.object(s, "observe", return_value=r), patch("sys.stdout", new_callable=StringIO) as out:
                args = ["--json"] + (["--days", str(detail)] if detail else [])
                self.assertEqual(s.main(args), 0)
                self.assertEqual(json.loads(out.getvalue())["api_calls"], r["api_calls"])
        fake = Fake()
        raw = run()
        fake.add(P9, raw)
        r = fake.report()
        with patch.object(s, "observe", return_value=r), patch("sys.stdout", new_callable=StringIO):
            self.assertEqual(s.main([]), 1)
        with patch("sys.stderr", new_callable=StringIO):
            with self.assertRaises(SystemExit) as exc:
                s.main(["--days", "31"])
            self.assertEqual(exc.exception.code, 2)


    @staticmethod
    def quota_headers(remaining):
        return {"X-RateLimit-Limit": "60",
                "X-RateLimit-Remaining": str(remaining),
                "X-RateLimit-Reset": str(int((NOW + timedelta(minutes=10)).timestamp())),
                "X-RateLimit-Resource": "core"}

    def quota_fake(self, fake, *, initial, missing_at=None, clock=None):
        """既存のfixtureを拡張。追加GETなし、応答の通常headerのみを観測。"""
        original = fake.open
        def opened(req, timeout):
            response = original(req, timeout)
            n = len(fake.requests)
            if n != missing_at:
                response.headers.update(self.quota_headers(max(0, initial - n)))
            if clock is not None:
                clock[0] += 3
            return response
        fake.open = opened

    def test_p19_r6_low_remaining_and_final_zero_are_not_partial(self):
        for initial in (13, 12, 8):
            for days in (None, 7):
                with self.subTest(initial=initial, days=days):
                    fake = self.normal()
                    self.quota_fake(fake, initial=initial)
                    result = fake.report(days)
                    self.assertEqual(result["api_calls"], 8)
                    self.assertFalse(result["partial"])
                    self.assertEqual(result["api_budget"]["remaining"], initial - 8)
                    self.assertEqual(result["api_budget"]["attempts"], 8)
                    self.assertEqual(result["api_budget"]["warning"], "low")
                    self.assertEqual(result["api_budget"]["limit_total"],
                                     50 if days is not None else 26)
                    self.assertTrue(all(not t["diagnostics"] for t in result["targets"]))
                    self.assertIn("予算警告", s.render(result))
                    self.assertIn("リセット予定", s.render(result))
                    self.assertIn("通常表示相当", s.render(result))
                    with patch.object(s, "observe", return_value=result), patch(
                            "sys.stdout", new_callable=StringIO) as out:
                        self.assertEqual(s.main(["--json"]), 0)
                        data = json.loads(out.getvalue())
                        self.assertEqual(data["api_budget"]["remaining"], initial - 8)
                        self.assertTrue("rate_observation" in data)
                        self.assertFalse(data["partial"])

    def test_p19_r6_missing_remaining_does_not_change_result(self):
        fake = self.normal()
        result = fake.report()
        self.assertFalse(result["partial"])
        self.assertEqual(result["api_calls"], 8)
        self.assertIsNone(result["api_budget"]["remaining"])
        self.assertIn("残量 不明", s.render(result))

    def test_p19_r6_latest_quota_missing_or_invalid_not_previous_success(self):
        for invalid in (False, True):
            with self.subTest(invalid=invalid):
                fake = self.normal()
                self.quota_fake(fake, initial=60, missing_at=8)
                orig = fake.open
                def opened(req, timeout):
                    response = orig(req, timeout)
                    if len(fake.requests) == 8 and invalid:
                        response.headers.update({
                            "X-RateLimit-Limit": "secret",
                            "X-RateLimit-Resource": "secret-other",
                            "Retry-After": "private-secret",
                        })
                    return response
                fake.open = opened
                result = fake.report()
                self.assertEqual(result["api_calls"], 8)
                self.assertFalse(result["partial"])
                self.assertIsNone(result["api_budget"]["remaining"])
                quota = result["rate_observation"]
                self.assertEqual(quota["diagnostic"], "QUOTA_HEADER_INVALID" if invalid else "QUOTA_UNKNOWN")
                self.assertEqual(quota["previous"]["remaining"], 53)
                rendered = s.render(result)
                self.assertIn("残量 不明", rendered)
                self.assertIn("以前の正常観測: 残量 53/60", rendered)
                self.assertIn("現在値ではありません", rendered)
                self.assertNotIn("secret", rendered + json.dumps(result))

    def test_p19_r6_zero_before_required_get_stops_as_partial(self):
        fake = self.normal()
        self.quota_fake(fake, initial=1)
        result = fake.report()
        self.assertTrue(result["partial"])
        self.assertEqual(result["api_calls"], 1)
        self.assertEqual(result["api_budget"]["attempts"], 1)
        self.assertIn("rate_limit", result["targets"][0]["diagnostics"])
        self.assertFalse(result["targets"][0]["schedule_history_complete"])
        self.assertEqual(result["targets"][1]["api_calls"], 0)
        with patch.object(s, "observe", return_value=result), patch(
                "sys.stdout", new_callable=StringIO) as out:
            self.assertEqual(s.main(["--json"]), 1)
            self.assertTrue(json.loads(out.getvalue())["partial"])

    def test_p19_r6_candidate_success_remains_unconfirmed_on_quota_stop(self):
        for days in (None, 7):
            with self.subTest(days=days):
                fake, recent, _ = self.r9_fixture()
                original = fake.open
                def opened(req, timeout):
                    response = original(req, timeout)
                    # 最新成功候補を先に直接照会しても、より新しい8件の
                    # 一部が未確認なら最新結果を確定してはならない。
                    if f"/runs/{recent}/" in req.full_url:
                        response.headers.update(self.quota_headers(0))
                    else:
                        response.headers.update(self.quota_headers(50))
                    return response
                fake.open = opened
                result = fake.report(days)
                info = result["targets"][0]
                self.assertTrue(result["partial"])
                self.assertEqual(info["any_success"]["run"]["run_id"], recent)
                self.assertTrue(info["any_success"]["newer_unconfirmed"])
                self.assertIn("rate_limit", info["diagnostics"])
                self.assertEqual(result["targets"][1]["api_calls"], 0)
                self.assertEqual(self.fetched(fake, recent), 1)

    def test_p19_r6_progress_json_and_get_counts(self):
        for days, expected in ((None, 17), (7, 25)):
            with self.subTest(days=days):
                fake, _, _ = self.r9_fixture()
                monotonic = [0]
                self.quota_fake(fake, initial=60, clock=monotonic)
                args = ["--json"] + (["--days", str(days)] if days else [])
                cls_original = s.PublicAPI
                def factory(*, detail=False, progress=None):
                    return cls_original(detail=detail, opener=fake, utcnow=lambda: NOW + timedelta(seconds=monotonic[0]),
                                        clock=lambda: monotonic[0], progress=progress)
                with patch.object(s, "PublicAPI", side_effect=factory), patch(
                        "sys.stdout", new_callable=StringIO) as out, patch(
                        "sys.stderr", new_callable=StringIO) as err, patch.object(
                        s, "datetime", wraps=datetime) as dt:
                    # Freeze cutoff to fixture NOW while UTC header observation advances.
                    dt.now.return_value = NOW
                    self.assertEqual(s.main(args), 0)
                report = json.loads(out.getvalue())
                self.assertEqual(report["api_calls"], expected)
                self.assertEqual(len(fake.requests), expected)
                self.assertEqual(report["api_budget"]["remaining"], 60 - expected)
                self.assertIn("観測中:", err.getvalue())
                self.assertIn("観測終了:", err.getvalue())
                self.assertNotIn("観測中:", out.getvalue())
                # 初回と終了以外の進捗は5秒未満で連続しない。
                progress = err.getvalue().splitlines()
                elapsed = [int(x.split("（", 1)[1].split("秒", 1)[0])
                           for x in progress[:-1]]
                self.assertTrue(all(b - a >= 5 for a, b in zip(elapsed, elapsed[1:])))

    def test_p19_r6_interrupt_stays_130_no_json_or_further_get(self):
        fake = self.normal()
        def fail(*_):
            raise KeyboardInterrupt
        fake.override = fail
        cls_original = s.PublicAPI
        def factory(*, detail=False, progress=None):
            return cls_original(detail=detail, opener=fake, utcnow=lambda: NOW,
                                clock=lambda: 0, progress=progress)
        with patch.object(s, "PublicAPI", side_effect=factory), patch(
                "sys.stdout", new_callable=StringIO) as out, patch(
                "sys.stderr", new_callable=StringIO) as err:
            self.assertEqual(s.main(["--json"]), 130)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("中断", err.getvalue())
        self.assertEqual(len(fake.requests), 1)

    def test_p19_r6_r10_failure_counts_and_quota_warning_independent(self):
        for days, expected in ((None, 17), (7, 26)):
            with self.subTest(days=days):
                fake, _, _ = self.r10_fixture(error=403)
                self.quota_fake(fake, initial=60)
                result = fake.report(days)
                self.assertEqual(result["api_calls"], expected)
                self.assertTrue(result["partial"])
                self.assertIn("http_403", result["targets"][0]["diagnostics"])
                self.assertNotIn("secret", s.render(result) + json.dumps(result))


if __name__ == "__main__":
    unittest.main()
