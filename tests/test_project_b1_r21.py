"""本人CLIの副作用直前フェンス。公開API・書込みは全て合成。"""
from datetime import timedelta
import unittest

import test_individual_control as t


class ApprovalFence(unittest.TestCase):
    def fixture(self):
        a = t.Approval()
        a.setUp()
        self.addCleanup(a.doCleanups)
        a.fake.extra.clear()
        return a

    def interrupted(self, a, position):
        with self.assertRaises(t.ctl.Stop):
            a.invoke("approve", "APPROVE")
        expected = [] if position < 3 else ["grant"]
        self.assertEqual([x[0] for x in a.fake.write_log], expected)
        self.assertEqual(a.cli.failure_phase, "before_secret" if position < 3 else "after_secret")
        with a.store.lock():
            pending = a.store.load()["pending"]
        if position >= 2:
            self.assertEqual(pending["stage"], "reserved" if position == 2 else "secret_written")
            self.assertIsNone(pending["approval_id"])
        if pending:
            self.assertEqual(a.invoke("status"), "PENDING")
            with self.assertRaises(t.ctl.Stop):
                a.invoke("approve", "APPROVE")
            self.assertEqual([x[0] for x in a.fake.write_log], expected)

    def inject(self, position, change):
        a = self.fixture()
        calls = []
        idle = a.gateway.idle

        def hooked():
            calls.append(1)
            if len(calls) == position:
                change(a)
            return idle()

        a.gateway.idle = hooked
        self.interrupted(a, position)
        self.assertGreaterEqual(len(calls), position)

    def test_idle_changes(self):
        changes = {
            "main": lambda a: setattr(a.fake, "main", "9" * 40),
            "control": lambda a: setattr(a.fake, "rows",
                                         t.changed(a.fake.rows, t.CORE, "disabled", 102)),
            "pull": lambda a: a.fake.prs[101].update(merged=False),
            "unreadable": lambda a: a.fake.prs.clear(),
            "request": lambda a: a.fake.comments.clear(),
            "expired": lambda a: setattr(a.clock, "now", t.NOW + timedelta(days=2)),
            "metadata": lambda a: setattr(a.fake, "metadata", [t.b.stamp(t.START)] * 2),
            "quota": lambda a: setattr(a.fake.budget.ready, "return_value", False),
        }
        for position in (1, 2, 3):
            for name, change in changes.items():
                with self.subTest(position=position, change=name):
                    self.inject(position, change)

    def test_changes_during_target_read(self):
        # 制御行を検査した後、対象の照会中にもmainが進み得る。
        for position in (2, 3):
            for action in ("main", "grant_expiry", "target", "read_error"):
                with self.subTest(position=position, action=action):
                    def change(a):
                        get = a.fake.get

                        def hook(endpoint, **kw):
                            result = get(endpoint, **kw)
                            if endpoint == "repos/" + t.CORE + "/issues/51":
                                if action == "main":
                                    a.fake.main = "9" * 40
                                elif action == "grant_expiry":
                                    a.clock.now += timedelta(seconds=t.ctl.GRANT_SECONDS)
                                elif action == "target":
                                    result["updated_at"] = t.b.stamp(t.NOW + timedelta(seconds=5))
                                else:
                                    raise t.ctl.Stop("API_TRANSIENT")
                            return result

                        a.fake.get = hook
                    self.inject(position, change)

    def test_fence_after_local_writes(self):
        a = self.fixture()
        mark = t.b.mark_v2

        def changed(store):
            mark(store)
            a.fake.main = "9" * 40

        with t.patch.object(t.b, "mark_v2", changed):
            self.interrupted(a, 2)

    def test_pre_send_reads_end_with_main(self):
        a = self.fixture()
        last = []
        a.fake.set_hook = a.fake.post_hook = lambda: last.append(a.fake.extra[-1])
        a.approve()
        self.assertEqual(last, [t.b.ROOT + "/git/ref/heads/main"] * 2)
        self.assertEqual([x[0] for x in a.fake.write_log], ["grant", "post"])
