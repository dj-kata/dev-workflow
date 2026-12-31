"""Step 19 PR-A: synthetic local-only four-repository preparation."""
from datetime import timedelta
import json
import unittest
from unittest.mock import patch

from tools import project_standing_candidates as c, project_standing_plan as p
from test_project_standing_candidates import body
from test_project_standing_plan import A, C, REPO, OTHER, NOW, MemoryStore, Opener, raw

CORE = "dj-kata/stream_helper_core"
IIDX = "dj-kata/inf_daken_counter_obsw"
NEW = ((CORE, 1, "issue"), (IIDX, 1, "pr"))
ALL = (A, C, *NEW)


def targets(n, r):
    return tuple(((REPO, OTHER, CORE, IIDX)[i % r], i + 1, "issue") for i in range(n))


class DraftTest(unittest.TestCase):
    def setUp(self):
        self.op = Opener()
        self.api = p.PublicMetadata(opener=self.op)
        self.plan = p.Planner(p.State(), self.api, now=lambda: NOW)
        self.plan.new(NOW + timedelta(days=2))

    def test_urls_duplicate_selection_discard_and_restart(self):
        self.assertEqual(tuple(p.parse_url(p.key_url(k)) for k in ALL), ALL)
        self.assertEqual(self.plan.add(ALL + NEW, ("working",)), (4, 2))
        self.plan.select_events(NEW, ("complete",))
        self.plan.validate_saving()
        saved = self.plan.staged()
        self.assertEqual(len(self.op.calls), 16)
        self.assertEqual(saved.payload()["version"], 2)
        self.assertFalse(hasattr(saved.draft.policy, "allows"))
        restarted = p.State.parse(p.compact(saved.payload()))
        self.assertEqual(restarted, saved)
        self.plan.remove(NEW)
        self.assertEqual(self.plan.staged().payload()["version"], 1)
        self.plan.discard(restarted)
        self.assertEqual(self.plan.staged(), saved)
        for bad in (CORE.upper(), CORE+"-other", "other/stream_helper_core"):
            with self.assertRaises(p.PlanError):
                p.parse_url(p.key_url((bad, 1, "issue")))

    def test_v1_not_reinterpreted_and_v2_never_importable(self):
        old = p.State(draft=p.Proposal(p.policy_parse(raw((A, C)))))
        self.assertEqual(p.State.parse(p.compact(old.payload())).payload(), old.payload())
        self.plan.add(ALL, ("working",))
        data = self.plan.staged().payload()
        for payload in (raw(ALL), p.compact(data["draft"]["policy"])):
            with self.assertRaises(p.PlanError):
                p.policy_parse(payload)
            for applied in (False, True):
                with self.assertRaises(p.PlanError):
                    self.plan.import_policy(payload, owner_applied=applied)
        self.assertEqual(len(self.op.calls), 8)
        for outer, inner in ((1, 1), (1, 2), (2, 1)):
            modified = json.loads(p.compact(data))
            modified["version"] = outer
            modified["draft"]["policy"]["version"] = inner
            with self.assertRaises(p.PlanError):
                p.State.parse(p.compact(modified))
        for ids in ([], [dict(x, repo_id=999) for x in data["draft"]["identities"]]):
            modified = dict(data, draft=dict(data["draft"], identities=ids))
            with self.assertRaises(p.PlanError):
                p.State.parse(p.compact(modified))
        for field, source in (("known", "known_import"), ("last_applied", "owner_reported_applied")):
            modified = dict(data)
            modified[field] = dict(proposal=data["draft"], noted_at=p.stamp(NOW), source=source)
            with self.assertRaises(p.PlanError):
                p.State.parse(p.compact(modified))

    def test_identity_failures(self):
        for key in NEW:
            repo = key[0]
            base = dict(full_name=repo, owner={"login":"dj-kata"}, id=p.REPOSITORY_IDS[repo],
                        private=False, visibility="public", html_url=f"https://github.com/{repo}")
            for invalid in (dict(id=999), dict(owner={"login":"other"}), dict(private=True),
                            dict(visibility="private"), dict(full_name=repo.upper())):
                self.op.overrides[repo] = dict(base, **invalid)
                self.assertIsNone(self.api.observe([key])[key].identity)
                self.assertEqual(self.api.calls, 1)

    def test_p21_menu_and_fresh_save(self):
        store, output = MemoryStore(), []
        menu = p.Menu(store, self.api, write=output.append, now=lambda: NOW)
        inputs = iter(["17", body(ALL+NEW), "END P21TEST", "ALL", "SUGGESTED SUGGESTED",
                       "IMPORT_CANDIDATES", "8", "SAVE", "16", "0"])
        menu.read = lambda _: next(inputs)
        with patch.object(c, "_nonce", return_value="P21TEST"):
            self.assertEqual(menu.run(), 0)
        self.assertEqual(len(self.op.calls), 24)
        self.assertIn("実行未許可", "\n".join(output))
        self.assertEqual(set(store.state.draft.items()), set(ALL))
        self.assertIsNone(store.state.known)
        self.assertIsNone(store.state.last_applied)

    def test_37_combinations_without_live_quota(self):
        cases = 0
        for n in (1, 4, 5, 10, 15, 16, 20, 30, 50, 100):
            for r in range(1, min(n, 4)+1):
                with self.subTest(n=n, r=r):
                    keys = targets(n, r)
                    parsed = c.parse_candidates(body(keys), p.draft_repositories(), p.REQUEST_EVENTS)
                    before = len(self.op.calls)
                    for _ in range(3):
                        rows = self.api.observe(parsed.keys)
                        self.assertTrue(all(row.identity for row in rows.values()))
                        self.assertEqual(self.api.calls, n+r)
                    self.assertEqual(len(self.op.calls)-before, 3*(n+r))
                    cases += 1
        self.assertEqual(cases, 37)

    def test_103_104_and_serialization_boundaries(self):
        keys = targets(100, 4)
        with patch.object(p, "MAX_GETS", 103):
            rows = self.api.observe(keys)
            self.assertEqual(self.api.calls, 103)
            self.assertEqual([row.diagnostic for row in rows.values() if not row.identity],
                             ["PUBLIC_CALL_LIMIT"])
        self.plan.add(keys, ("working",))
        self.assertEqual(self.api.calls, 104)
        state = self.plan.staged()
        packed = p.compact(state.payload())
        self.assertLessEqual(len(packed), p.STATE_BYTES)
        self.assertEqual(p.State.parse(packed), state)
        self.assertLessEqual(len(p.compact(state.draft.payload()["policy"])), p.MAX_POLICY_BYTES)
        padded = body(keys).ljust(16384)
        c.parse_candidates(padded, p.draft_repositories(), p.REQUEST_EVENTS)
        with self.assertRaises(c.CandidateError):
            c.parse_candidates(padded+" ", p.draft_repositories(), p.REQUEST_EVENTS)
        worker = raw(targets(100, 2)).ljust(16384)
        p.policy_parse(worker)
        with self.assertRaises(p.PlanError):
            p.policy_parse(worker+" ")
        with self.assertRaises(p.PlanError):
            self.plan.add([(CORE, 101, "pr")], ("working",))
        huge = json.loads(raw([(IIDX, 2**31-i-1, "issue") for i in range(100)], events=p.REQUEST_EVENTS))
        huge["version"] = 2
        self.assertLessEqual(len(p.compact(huge)), p.MAX_POLICY_BYTES)
        self.assertEqual(len(p.local_policy(huge).items), 100)
        huge["items"][0]["repository"] = "x" * 1000
        self.assertGreater(len(p.compact(huge)), p.MAX_POLICY_BYTES)
        with self.assertRaises(p.PlanError):
            p.local_policy(huge)
