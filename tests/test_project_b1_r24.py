"""R24: long candidate scans must not hide a newly busy approval path."""
from datetime import timedelta
import unittest

import test_individual_control as t


class LateChange(unittest.TestCase):
    def exercise(self, phase, change):
        owner = t.Approval()
        self.addCleanup(owner.doCleanups)
        owner.setUp()
        api = owner.fake
        api.extra.clear()
        api.comments.extend(dict(id=50000+i, body="old") for i in range(2299))
        expected = [] if phase == "grant" else ["grant"]
        reads = api.get
        scans = []
        late = []
        writes = lambda: [x[0] for x in api.write_log]

        def hook(path, **kw):
            value = reads(path, **kw)
            if "/comments?" in path and path.endswith("&page=1"):
                scans.append(writes())
                if len(scans) == (3 if phase == "grant" else 4):
                    self.assertEqual(writes(), expected)
                    owner.clock.now += timedelta(seconds=5)
                    if change == "metadata":
                        api.metadata = [api.metadata[0], t.b.stamp(owner.clock.now)]
                    elif change == "recovery":
                        api.recovery_present = True
                    elif change in t.ctl.ACTIVE_STATUSES:
                        api.active = {change}
                    owner.clock.now += timedelta(seconds=15)
            if len(scans) == (3 if phase == "grant" else 4) and writes() == expected:
                if "/runs?status=" in path:
                    late.append(path)
                    if change == "quota":
                        api.budget.ready.return_value = False
                if "/secrets?" in path and change == "read_error":
                    raise t.ctl.Stop("API_TRANSIENT")
            return value

        api.get = hook
        if change == "normal":
            self.assertEqual(owner.invoke("approve", "APPROVE"), "POSTED_PENDING")
            self.assertEqual(writes(), ["grant", "post"])
            self.assertEqual(len(late), 5)
        else:
            with self.assertRaises(t.ctl.Stop) as stop:
                owner.invoke("approve", "APPROVE")
            code = {"metadata": "SECRET_METADATA_CHANGED", "recovery": "RECOVERY_CONFIGURATION_PRESENT",
                    "quota": "B1_BUDGET_HOLD", "read_error": "API_TRANSIENT"}
            self.assertEqual(str(stop.exception), code.get(change, "WORKFLOW_ACTIVE_RECHECK"))
            self.assertTrue(late)
            self.assertEqual(writes(), expected)
            api.get = reads
            self.assertEqual(owner.invoke("status"), "PENDING")
            with owner.store.lock():
                pending = owner.store.load()["pending"]
            self.assertEqual(pending["stage"], "reserved" if phase == "grant" else "secret_written")
            with self.assertRaises(t.ctl.Stop):
                owner.invoke("approve", "APPROVE")
            self.assertEqual(writes(), expected)

    def test_before_grant(self):
        for change in ("normal", "metadata", "recovery", "quota", "read_error", *t.ctl.ACTIVE_STATUSES):
            with self.subTest(change=change):
                self.exercise("grant", change)

    def test_before_post(self):
        for change in ("normal", "metadata", "recovery", "quota", "read_error", *t.ctl.ACTIVE_STATUSES):
            with self.subTest(change=change):
                self.exercise("post", change)
