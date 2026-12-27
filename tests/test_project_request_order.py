"""R6 cross-run ordering: old approval cannot restore obsolete intent."""
from dataclasses import replace
from datetime import timedelta
import unittest

from tools import project_request_worker as w
from tools.project_api import ProjectAPI
from tools.project_request_ledger import Ledger
from test_project_api import FakeGitHub
from test_project_request_ledger import FakeGit, ANCHOR
from test_project_request_worker import FakeIngress, NOW, cfg, envelope


class ProjectRequestOrderTest(unittest.TestCase):
    def setup_project(self):
        fake = FakeGitHub()
        api = ProjectAPI(fake)
        fake.registered = True
        fake.values.update(status="status_in_progress", category="category_task",
                           target="target_now", next_step=api.config.next_steps["working"])
        return fake, api

    def test_late_old_approval_after_newer_apply_and_manual_state_reset(self):
        for same_second in (False, True):
            with self.subTest(same_second=same_second):
                fake, api = self.setup_project()
                git = FakeGit()
                old = envelope(101, number=7, expected_revision="2026-12-27T00:00:01Z")
                new = envelope(102, number=7, expected_revision="2026-12-27T00:00:01Z",
                               event="verification", next_step_code="verification")
                if not same_second:
                    new = replace(new, created_at=old.created_at + timedelta(seconds=1))
                self.assertTrue(w.process(FakeIngress([new]), Ledger(git, ANCHOR),
                                          lambda: api, cfg(), clock=lambda: NOW))
                self.assertEqual(fake.values["action"], "action_verification")
                # Owner changes Project fields manually; content revision is
                # unchanged and all old input preconditions happen to match.
                fake.values.update(action=None, next_step=api.config.next_steps["working"])
                fake.item_revision = "2026-12-27T11:30:00Z"
                before = list(fake.writes)
                accesses = []
                def factory():
                    accesses.append(True)
                    return api
                # Same private ledger but entirely fresh worker/cache.
                self.assertFalse(w.process(FakeIngress([old, new]), Ledger(git, ANCHOR),
                                           factory, cfg(), clock=lambda: NOW))
                self.assertEqual(fake.writes, before)
                self.assertEqual(accesses, [])
                self.assertIsNone(fake.values["action"])
                self.assertEqual(Ledger(git, ANCHOR).read().terminal[101].state, "stale")


class VerifiedNoopOrderTest(unittest.TestCase):
    setup_project = ProjectRequestOrderTest.setup_project

    def test_verified_unchanged_apply_advances_order(self):
        fake, api = self.setup_project()
        fake.values.update(action="action_verification",
                           next_step=api.config.next_steps["verification"])
        new = envelope(102, number=7, expected_revision="2026-12-27T00:00:01Z",
                       event="verification", next_step_code="verification",
                       expected_action="verification", expected_next_step_code="verification")
        old = envelope(101, number=7, expected_revision="2026-12-27T00:00:01Z")
        git = FakeGit()
        self.assertTrue(w.process(FakeIngress([new]), Ledger(git, ANCHOR),
                                  lambda: api, cfg(), clock=lambda: NOW))
        self.assertEqual(fake.writes, [])  # P3 verified UNCHANGED, still an apply intent
        self.assertEqual(Ledger(git, ANCHOR).read().terminal[102].state, "succeeded")
        fake.values.update(action=None, next_step=api.config.next_steps["working"])
        accesses = []
        self.assertFalse(w.process(FakeIngress([old]), Ledger(git, ANCHOR),
                                   lambda: accesses.append(True), cfg(), clock=lambda: NOW))
        self.assertEqual(accesses, [])
        self.assertEqual(Ledger(git, ANCHOR).read().terminal[101].state, "stale")


class PrivateRevisionOrderTest(unittest.TestCase):
    setup_project = ProjectRequestOrderTest.setup_project

    def test_manual_change_without_newer_ledger_request_is_stale_even_same_second(self):
        for equal in (False, True):
            with self.subTest(equal=equal):
                fake, api = self.setup_project()
                old = envelope(101, number=7, expected_revision="2026-12-27T00:00:01Z")
                # Owner's manual edits returned the expected field values;
                # issue updatedAt did not change, but private item did.
                changed = old.created_at + timedelta(seconds=0 if equal else 1)
                fake.item_revision = changed.strftime("%Y-%m-%dT%H:%M:%SZ")
                git = FakeGit()
                self.assertFalse(w.process(FakeIngress([old]), Ledger(git, ANCHOR),
                                           lambda: api, cfg(), clock=lambda: NOW))
                self.assertEqual(fake.writes, [])
                self.assertEqual(Ledger(git, ANCHOR).read().terminal[101].state, "failed")
                # A genuinely new request after the item change can proceed.
                fresh = replace(old, comment_id=102, created_at=changed + timedelta(seconds=1))
                self.assertTrue(w.process(FakeIngress([fresh]), Ledger(git, ANCHOR),
                                          lambda: api, cfg(), clock=lambda: NOW))
                self.assertEqual(fake.values["action"], "action_review")

    def test_item_revision_changed_after_preflight_is_rejected_by_p3(self):
        fake, api = self.setup_project()
        req = envelope(101, number=7, expected_revision="2026-12-27T00:00:01Z")
        git = FakeGit()
        def guard(api, request, created_at):
            bound = w.bind_private_item_revision(api, request, created_at)
            self.assertEqual(bound.expected_item_revision, fake.item_revision)
            fake.item_revision = "2026-12-27T11:30:00Z"
            return bound
        self.assertFalse(w.process(FakeIngress([req]), Ledger(git, ANCHOR),
                                   lambda: api, cfg(), clock=lambda: NOW, revision_guard=guard))
        self.assertEqual(fake.writes, [])
        self.assertEqual(Ledger(git, ANCHOR).read().terminal[101].state, "failed")


class LedgerOrderSemantics(unittest.TestCase):
    def setUp(self):
        from tools.project_request_ledger import target_key
        self.git = FakeGit()
        self.book = Ledger(self.git, ANCHOR)
        self.key = target_key("dj-kata/sdvx_helper", "issue", 76)
        self.other = target_key("dj-kata/dev-workflow", "issue", 76)

    def metadata(self, second, *, key=None, apply=True):
        return dict(target_key=key or self.key,
                    request_created_at=f"2026-12-27T00:00:{second:02}.000000Z",
                    apply=apply)

    def claim(self, ident, second, *, key=None, apply=True, run=42):
        return self.book.claim(ident, "b"*64, run, **self.metadata(second, key=key, apply=apply))

    def test_order_time_then_id_and_distinct_items(self):
        self.assertEqual(self.claim(102, 5), "CLAIMED")
        self.book.finish(102, "b"*64, 42, "succeeded")
        self.book = Ledger(self.git, ANCHOR)
        self.assertEqual(self.claim(999, 4), "STALE_ORDER")  # creation earlier; larger id
        self.assertEqual(self.claim(101, 5), "STALE_ORDER")  # same second; smaller id
        self.assertEqual(self.claim(100, 1, key=self.other), "CLAIMED")
        self.book.finish(100, "b"*64, 42, "succeeded")
        self.assertEqual(self.claim(103, 5), "CLAIMED")
        self.book.finish(103, "b"*64, 42, "succeeded")
        self.assertEqual(self.book.unresolved(), ())
        observed = self.book.read()
        self.assertEqual(observed.terminal[101].state, "stale")
        self.assertNotIn(101, observed.started)

    def test_dryrun_and_known_failed_do_not_advance_applied_watermark(self):
        self.assertEqual(self.claim(103, 8, apply=False), "CLAIMED")
        self.book.finish(103, "b"*64, 42, "previewed")
        self.assertEqual(self.claim(102, 7), "CLAIMED")
        self.book.finish(102, "b"*64, 42, "failed")
        self.assertEqual(self.claim(101, 6), "CLAIMED")
        self.book.finish(101, "b"*64, 42, "succeeded")
        self.assertEqual(self.claim(104, 5, apply=False), "STALE_ORDER")
        self.assertEqual(self.claim(105, 7), "CLAIMED")

    def test_unknown_apply_abandon_only_fences_same_target_not_success(self):
        self.assertEqual(self.claim(102, 8), "CLAIMED")
        self.assertEqual(self.claim(101, 7), "UNRESOLVED_OTHER")
        self.assertEqual(self.claim(100, 1, key=self.other), "UNRESOLVED_OTHER")
        self.book.abandon(102, "b"*64, recovery_run_id=43)
        self.book = Ledger(self.git, ANCHOR)
        self.assertEqual(self.claim(101, 7), "STALE_ORDER")
        self.assertEqual(self.book.read().terminal[102].state, "abandoned")
        self.assertEqual(self.claim(100, 1, key=self.other), "CLAIMED")
        self.book.finish(100, "b"*64, 42, "failed")
        self.assertEqual(self.claim(103, 8), "CLAIMED")

    def test_abandoned_preview_does_not_fence_older_apply(self):
        self.assertEqual(self.claim(102, 8, apply=False), "CLAIMED")
        self.book.abandon(102, "b"*64, recovery_run_id=43)
        self.assertEqual(self.claim(101, 7), "CLAIMED")
        self.book.finish(101, "b"*64, 42, "succeeded")

    def test_legacy_or_tampered_stale_receipt_fails_closed(self):
        from tools.project_request_ledger import LedgerError, Record
        legacy = (b'{"digest":"' + b'b'*64 +
                  b'","request_id":101,"run_id":42,"schema":1,"state":"started"}\n')
        self.git.raw_append("requests/101/started.json", legacy)
        with self.assertRaises(LedgerError):
            self.book.read()
        git = FakeGit()
        forged = Record(101, "b"*64, 42, "stale", **self.metadata(3))
        git.raw_append(forged.path, forged.encode())
        with self.assertRaises(LedgerError):
            Ledger(git, ANCHOR).read()

    def test_stale_receipt_replay_and_metadata_mismatch(self):
        self.claim(102, 5)
        self.book.finish(102, "b"*64, 42, "succeeded")
        self.assertEqual(self.claim(101, 4), "STALE_ORDER")
        before = list(self.git.writes)
        self.book = Ledger(self.git, ANCHOR)
        self.book.read()
        self.assertEqual(self.book.replay_status(101, "b"*64, **self.metadata(4)), "REPLAY_TERMINAL")
        self.assertEqual(self.book.replay_status(101, "b"*64, **self.metadata(4, key=self.other)), "DIGEST_CONFLICT")
        self.assertEqual(self.claim(101, 4), "REPLAY_TERMINAL")
        self.assertEqual(self.git.writes, before)

    def test_competing_newer_claim_cas_rejects_old_even_if_rechecked(self):
        from tools.project_request_ledger import LedgerError
        rival = Ledger(self.git, ANCHOR)
        def interleave():
            self.assertEqual(rival.claim(102, "b"*64, 43, **self.metadata(8)), "CLAIMED")
            rival.finish(102, "b"*64, 43, "succeeded")
        self.git.interleave = interleave
        with self.assertRaises(LedgerError):
            self.claim(101, 7)
        self.assertEqual(Ledger(self.git, ANCHOR).claim(101, "b"*64, 44,
                         **self.metadata(7)), "STALE_ORDER")
