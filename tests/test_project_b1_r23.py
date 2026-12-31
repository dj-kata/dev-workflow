"""R23: P12本人操作。合成HTTP、認証・外部通信なし。"""
from datetime import timedelta
import json
from types import SimpleNamespace
import unittest

import test_individual_control as t
from test_projectctl import approval

ctl = t.ctl


class BudgetTests(unittest.TestCase):
    def owner(self, count=1):
        a = t.Approval()
        a.setUp()
        self.addCleanup(a.doCleanups)
        a.fake.extra.clear()
        a.fake.comments.extend(dict(id=50000+i, body="old") for i in range(count-1))
        return a

    def decreasing(self, a, remaining=5000, change=None):
        # 実際のGh引数・応答parserを通す。Secretコマンド内の分は合成費用。
        reset = int(ctl.time.time()) + 1800

        def run(args, **kw):
            nonlocal remaining
            if args[1] == "secret":
                remaining -= ctl.GRANT_COST
                a.fake.set_grant(json.loads(kw["input"]))
                return SimpleNamespace(returncode=0, stdout=b"")
            if "POST" in args:
                remaining -= 1
                a.fake.post_approval(t.INTAKE, json.loads(kw["input"])["body"])
                return SimpleNamespace(returncode=0, stdout=json.dumps(next(c for c in a.fake.comments if c["body"] == json.loads(kw["input"])["body"])).encode())
            result = a.fake.get(args[-1])
            remaining -= 1
            status, expiry = 200, reset
            if change:
                status, remaining, expiry = change(args[-1], remaining, expiry)
            raw = (f"HTTP/2 {status}\nX-RateLimit-Remaining: {remaining}\n"
                   f"X-RateLimit-Reset: {expiry}\nX-RateLimit-Resource: core\n"
                   "X-RateLimit-Limit: 5000\n\n").encode()
            return SimpleNamespace(returncode=int(status != 200),
                                   stdout=raw + json.dumps(result).encode())

        a.gateway.gh = ctl.Gh("fake", a.path, a.path, runner=run)
        return a.gateway.gh.budget

    def test_decreasing_headers_and_page_costs(self):
        for n in (1, 99, 100, 101, 2000, 2300, 9000, 9998):
            with self.subTest(n=n):
                a = self.owner(n)
                budget = self.decreasing(a)
                a.approve()
                gets = 90 + 4 * (n // 100) + (n + 1) // 100
                self.assertEqual(len(a.fake.extra), gets)
                self.assertEqual(budget.remaining, 5000 - gets - ctl.GRANT_COST - 1)
                self.assertEqual([w[0] for w in a.fake.write_log], ["grant", "post"])

    def test_full_after_post_holds_before_writes(self):
        a = self.owner(9999)
        with self.assertRaisesRegex(ctl.Stop, "COMMENTS_LIMIT"):
            a.approve()
        self.assertFalse(a.fake.write_log)

    def test_expired_and_approved_no_target_reads(self):
        a = self.owner()
        for i in range(900):
            req = t.request(50000+i, repository=t.CORE)
            a.fake.comments.extend((req, approval(60000+i, req),
                                    t.request(70000+i, t.NOW-timedelta(days=2), repository=t.CORE)))
        self.decreasing(a)
        a.approve()
        self.assertEqual(a.fake.extra.count("repos/"+t.CORE+"/issues/51"), 4)

    def test_many_unchecked_conflicts_are_not_truncated(self):
        a = self.owner()
        a.fake.comments.extend(t.request(50000+i, repository=t.CORE) for i in range(2500))
        self.decreasing(a)
        with self.assertRaisesRegex(ctl.Stop, "B1_BUDGET_HOLD"):
            a.approve()
        self.assertNotIn("repos/"+t.CORE, a.fake.extra)
        self.assertFalse(a.fake.write_log)

    def test_decreasing_boundary(self):
        # 初回14 GET、reserve時の対象照会直前まで11 GET、対象2、
        # metadata最大100 + idle5、予約後1326。
        self.assertEqual(ctl.approval_reserve("reserve", 1, 1, 1), 1326)
        for delta in (-1, 0, 1):
            with self.subTest(delta=delta):
                a = self.owner()
                self.decreasing(a, 14 + 11 + 2 + 105 + 1326 + delta)
                if delta < 0:
                    with self.assertRaisesRegex(ctl.Stop, "B1_BUDGET_HOLD"):
                        a.approve()
                    self.assertFalse(a.fake.write_log)
                else:
                    a.approve()

    def test_scan_growth_before_new_target_reads(self):
        for change in ("pages", "candidates"):
            with self.subTest(change=change):
                a = self.owner(98)
                old = a.gateway.idle
                def idle():
                    old()
                    if not a.fake.write_log:
                        if change == "pages":
                            a.fake.comments.extend([dict(id=200, body="x"), dict(id=201, body="y")])
                        else:
                            a.fake.comments.append(t.request(300, repository=t.CORE))
                        # 旧件数ならgrant最終GET＋対象照合まで可能。
                        a.fake.budget.ready.side_effect = lambda need: need <= 1012
                a.gateway.idle = idle
                with self.assertRaisesRegex(ctl.Stop, "B1_BUDGET_HOLD"):
                    a.approve()
                self.assertEqual(a.fake.extra.count("repos/"+t.CORE), 2)
                self.assertFalse(a.fake.write_log)

    def test_growth_during_post_confirmation(self):
        a = self.owner(98)
        self.decreasing(a)
        a.fake.post_hook = lambda: a.fake.comments.append(dict(id=600, body="other"))
        a.approve()
        self.assertEqual(len(a.fake.extra), 91)

    def test_http_failure_or_changed_reset(self):
        for status in (200, 403, 429):
            with self.subTest(status=status):
                a = self.owner()
                def change(path, left, reset):
                    if path.endswith("/issues/48") and len(a.fake.extra) > 14:
                        return status, left, reset + 1
                    return 200, left, reset
                self.decreasing(a, change=change)
                with self.assertRaises(ctl.Stop):
                    a.approve()
                self.assertFalse(a.fake.write_log)

    def test_page_response_loss_stops_before_next_page(self):
        a = self.owner(101)
        def change(path, left, reset):
            if "/comments?" in path and path.endswith("page=1") and a.fake.extra.count(path) == 2:
                return 200, left, reset + 1
            return 200, left, reset
        self.decreasing(a, change=change)
        with self.assertRaisesRegex(ctl.Stop, "B1_BUDGET_HOLD"):
            a.approve()
        self.assertEqual(sum(p.endswith("page=2") and "/comments?" in p for p in a.fake.extra), 1)
        self.assertFalse(a.fake.write_log)

    def test_header_degradation_stops_fresh_control_or_target_reads(self):
        for section in ("control", "target"):
            with self.subTest(section=section):
                a = self.owner()
                def change(path, left, reset):
                    match = ("/contents/" in path if section == "control" else
                             path == "repos/"+t.CORE)
                    if match and a.fake.extra.count(path) == 3:
                        return 200, left, reset + 1
                    return 200, left, reset
                self.decreasing(a, change=change)
                with self.assertRaises(ctl.Stop):
                    a.approve()
                if section == "control":
                    self.assertEqual(sum("/pulls/" in p for p in a.fake.extra), 2)
                else:
                    self.assertEqual(a.fake.extra.count("repos/"+t.CORE+"/issues/51"),2)
                self.assertFalse(a.fake.write_log)
