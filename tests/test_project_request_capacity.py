"""R8 capacity checks before any Project or ledger mutation."""
from unittest import TestCase
from unittest.mock import patch

from tools import project_request_ledger as ledger
from tools import project_request_worker as w
from tools.project_request_ledger import Ledger, LedgerError
from test_project_request_ledger import FakeGit, ANCHOR, D1, D2, fixture_metadata, fixture_record
import test_project_request_order as order_tests
from test_project_request_worker import FakeIngress, NOW, cfg, envelope


class CapacityTests(TestCase):
    def claim(self, book, ident=1, digest=D1, run=10, **metadata):
        return book.claim(ident, digest, run, **(metadata or fixture_metadata(ident)))

    def assert_blocked(self, git, action):
        before = (git.tip, list(git.writes))
        with self.assertRaisesRegex(LedgerError, "^LEDGER_CAPACITY_INSUFFICIENT$"):
            action()
        self.assertEqual((git.tip, git.writes), before)
        self.assertEqual(Ledger(git, ANCHOR).read().head, before[0])

    def test_worker_one_remaining_never_starts_project_or_ledger(self):
        fake, api = order_tests.ProjectRequestOrderTest.setup_project(self)
        git = FakeGit()
        req = envelope(101, number=7, expected_revision="2026-12-27T00:00:01Z")
        accesses = []
        def factory():
            accesses.append(True)
            return api
        with patch.object(ledger, "MAX_HISTORY", 1):
            self.assert_blocked(git, lambda: w.process(
                FakeIngress([req]), Ledger(git, ANCHOR), factory, cfg(), clock=lambda: NOW))
        self.assertEqual(fake.writes, [])
        self.assertEqual(accesses, [])

    def test_normal_boundaries_and_replays(self):
        for remaining in (0, 1, 2, 3):
            with self.subTest(remaining=remaining):
                git = FakeGit()
                book = Ledger(git, ANCHOR)
                self.claim(book)
                book.finish(1, D1, 10, "succeeded")
                with patch.object(ledger, "MAX_HISTORY", 2 + remaining):
                    fresh = Ledger(git, ANCHOR)
                    before = list(git.writes)
                    self.assertEqual(self.claim(fresh), "REPLAY_TERMINAL")
                    self.assertEqual(fresh.finish(1, D1, 10, "succeeded"), "REPLAY_TERMINAL")
                    self.assertEqual(git.writes, before)
                    if remaining < 2:
                        self.assert_blocked(git, lambda: self.claim(fresh, 2))
                    else:
                        self.assertEqual(self.claim(fresh, 2), "CLAIMED")
                        fresh.finish(2, D1, 10, "succeeded")
                        self.assertEqual(len(Ledger(git, ANCHOR).read().blobs), 4)
                        self.assert_blocked(git, lambda: self.claim(fresh, 3))

    def test_preview_also_reserves_terminal_capacity(self):
        git = FakeGit()
        with patch.object(ledger, "MAX_HISTORY", 1):
            self.assert_blocked(git, lambda: self.claim(
                Ledger(git, ANCHOR), **fixture_metadata(1, False)))

    def test_stale_can_use_last_slot_and_replay(self):
        git = FakeGit()
        book = Ledger(git, ANCHOR)
        metadata = fixture_metadata(1)
        self.claim(book, 2, **metadata)
        book.finish(2, D1, 10, "succeeded")
        with patch.object(ledger, "MAX_HISTORY", 3):
            self.assertEqual(self.claim(book, 1, **metadata), "STALE_ORDER")
            self.assertEqual(len(Ledger(git, ANCHOR).read().blobs), 3)
            self.assertEqual(self.claim(book, 1, **metadata), "REPLAY_TERMINAL")
            self.assert_blocked(git, lambda: self.claim(book, 3, **metadata))
            self.assert_blocked(git, lambda: self.claim(book, 0x100, **{
                **metadata, "request_created_at": "2026-12-26T00:00:00.000000Z"}))

    def test_orphan_terminal_and_abandon_at_reserved_limit(self):
        for state in ("succeeded", "failed", "previewed", "abandoned"):
            with self.subTest(state=state), patch.object(ledger, "MAX_HISTORY", 2):
                git = FakeGit()
                metadata = fixture_metadata(1, state != "previewed")
                self.claim(Ledger(git, ANCHOR), **metadata)
                fresh = Ledger(git, ANCHOR)
                self.assertEqual(self.claim(fresh, 2), "UNRESOLVED_OTHER")
                self.assertEqual(fresh.unresolved(), ((1, D1, 10),))
                if state == "abandoned":
                    action = lambda: fresh.abandon(1, D1, recovery_run_id=20)
                else:
                    action = lambda: fresh.finish(1, D1, 10, state)
                self.assertEqual(action(), "FINISHED")
                self.assertEqual(action(), "REPLAY_TERMINAL")
                self.assertEqual(Ledger(git, ANCHOR).read().terminal[1].state, state)
                self.assert_blocked(git, lambda: self.claim(fresh, 2))

    def test_preexisting_full_orphan_remains_readable_no_append(self):
        for abandon in (False, True):
            with self.subTest(abandon=abandon), patch.object(ledger, "MAX_HISTORY", 1):
                git = FakeGit()
                record = fixture_record(1, D1, 10, "started")
                git.raw_append(record.path, record.encode())  # legacy oversubscription
                book = Ledger(git, ANCHOR)
                self.assertEqual(book.unresolved(), ((1, D1, 10),))
                self.assert_blocked(git, lambda: book.abandon(1, D1, recovery_run_id=20)
                                    if abandon else book.finish(1, D1, 10, "succeeded"))

    def test_boundary_competing_claim_cas_and_retry(self):
        git = FakeGit()
        with patch.object(ledger, "MAX_HISTORY", 2):
            book, rival = Ledger(git, ANCHOR), Ledger(git, ANCHOR)
            def winner():
                self.claim(rival, 2)
                rival.finish(2, D1, 10, "failed")
            git.interleave = winner
            with self.assertRaisesRegex(LedgerError, "LEDGER_NON_FAST_FORWARD"):
                self.claim(book)
            self.assertEqual(set(Ledger(git, ANCHOR).read().terminal), {2})
            self.assert_blocked(git, lambda: self.claim(book))

    def test_worker_rechecks_capacity_after_first_completed_request(self):
        fake, api = order_tests.ProjectRequestOrderTest.setup_project(self)
        git = FakeGit()
        first = envelope(101, number=7, expected_revision="2026-12-27T00:00:01Z")
        second = envelope(102, number=8, expected_revision="2026-12-27T00:00:01Z")
        accesses = []
        def factory():
            accesses.append(True)
            return api
        with patch.object(ledger, "MAX_HISTORY", 3):
            with self.assertRaisesRegex(LedgerError, "^LEDGER_CAPACITY_INSUFFICIENT$"):
                w.process(FakeIngress([first, second]), Ledger(git, ANCHOR),
                          factory, cfg(), clock=lambda: NOW)
            self.assertEqual(accesses, [True])
            self.assertEqual(len(fake.writes), 2)
            self.assertEqual(len(git.writes), 6)
            fresh = Ledger(git, ANCHOR)
            self.assertEqual(fresh.read().terminal[101].state, "succeeded")
            self.assertNotIn(102, fresh.read().started)
            self.assertTrue(w.process(FakeIngress([first]), fresh, factory, cfg(), clock=lambda: NOW))
            self.assert_blocked(git, lambda: w.process(
                FakeIngress([second]), fresh, factory, cfg(), clock=lambda: NOW))
            self.assertEqual(accesses, [True])
            self.assertEqual(len(fake.writes), 2)
