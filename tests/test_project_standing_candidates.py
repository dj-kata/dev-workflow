"""P21 D synthetic parser / actual Menu entry point; no live network."""
from datetime import timedelta
import json
import unittest
from unittest.mock import patch

from tools import project_standing_plan as p
from tools import project_standing_candidates as c
from test_project_standing_plan import A, B, C, REPO, OTHER, NOW, FakeAPI, Opener, MemoryStore, identity


def target(key):
    repo, number, kind = key
    return {"repository": repo, "number": number, "kind": kind, "relation": "explicit", "parent": None}


def payload(keys=(A,), events=("working", "review"), days=7):
    return {"version": 1, "targets": [target(k) for k in keys],
            "suggested_events": list(events), "suggested_days": days}


def body(keys=(A,), **kw):
    return json.dumps(payload(keys, **kw), separators=(",", ":"))


class Parser(unittest.TestCase):
    def parse(self, text):
        return c.parse_candidates(text, {REPO, OTHER}, p.REQUEST_EVENTS)

    def test_valid_and_duplicate_deterministic(self):
        value = self.parse(body((A, B, A, C)))
        self.assertEqual(value.keys, (A, B, C))
        self.assertEqual(value.duplicate_count, 1)
        self.assertEqual(value.suggested_events, ("working", "review"))
        self.assertEqual(value.suggested_days, 7)
        self.assertEqual(len(value.digest), 32)
        self.assertNotEqual(value.digest, self.parse(body((A, B, A, C))+" ").digest)

    def test_strict_fields_types_and_relation(self):
        bad = [
            {"version": True}, {"version": 1.0}, {"version": 2},
            {"extra": "command"}, {"targets": []}, {"targets": None},
            {"targets": ["https://github.com/"]}, {"suggested_events": []},
            {"suggested_events": ["working", "working"]}, {"suggested_events": ["setup"]},
            {"suggested_events": [True]}, {"suggested_days": True}, {"suggested_days": 1.0},
            {"suggested_days": 0}, {"suggested_days": 31}, {"suggested_days": "7"},
        ]
        fields = [
            {"repository": "evil/x"}, {"repository": REPO.upper()}, {"repository": REPO+"\n"},
            {"number": True}, {"number": 1.0}, {"number": 0}, {"number": -1},
            {"number": 2**31}, {"kind": "pull"}, {"relation": "child"}, {"relation": ["explicit"]},
            {"parent": A[1]}, {"url": "https://example.invalid"}, {"script": "whatever"},
        ]
        for change in bad + [{"targets": [dict(target(A), **change)]} for change in fields]:
            with self.subTest(change=change), self.assertRaises(c.CandidateError):
                self.parse(json.dumps(dict(payload(), **change)))
        for key in payload():
            obj = payload()
            del obj[key]
            with self.subTest(missing=key), self.assertRaises(c.CandidateError):
                self.parse(json.dumps(obj))
        for key in target(A):
            obj = payload()
            del obj["targets"][0][key]
            with self.subTest(missing_target=key), self.assertRaises(c.CandidateError):
                self.parse(json.dumps(obj))

    def test_duplicate_json_keys_malformed_and_nonfinite(self):
        src = body()
        for changed in (src.replace('"version":1', '"version":1,"version":1'),
                        src.replace('"number":1', '"number":1,"number":1'),
                        src.replace('"version":1', '"version":NaN'),
                        src.replace('"version":1', '"version":Infinity'),
                        src.replace('"number":1', '"number":1e0'),
                        "[]", "null", "["*2000, chr(96)*3+"json\n"+src+"\n"+chr(96)*3,
                        src+" {}", src+"\ud800", src[:-1]):
            with self.subTest(changed=repr(changed)[:100]), self.assertRaises(c.CandidateError):
                self.parse(changed)

    def test_limits_and_kind_conflict(self):
        src = body(tuple((REPO, i+1, "issue") for i in range(100)))
        self.assertEqual(len(self.parse(src).keys), 100)
        padded = src + " "*(c.MAX_CANDIDATE_BYTES-len(src.encode()))
        self.parse(padded)
        for changed in (padded+" ", body((A,)*101), body((A, (REPO, A[1], "pr")))):
            with self.subTest(length=len(changed)), self.assertRaises(c.CandidateError):
                self.parse(changed)


class MenuTest(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(c, "_nonce", return_value="P21TEST")
        patcher.start()
        self.addCleanup(patcher.stop)

    def setup_menu(self, state=p.State(), api=None):
        api = api or FakeAPI()
        store = MemoryStore(state)
        output = []
        menu = p.Menu(store, api, write=output.append, now=lambda: NOW)
        return menu, store, api, output

    def run_menu(self, menu, seq):
        it = iter(seq)
        menu.read = lambda _: next(it)
        self.assertEqual(menu.run(), 0)
        self.assertEqual(list(it), [])

    def candidate_input(self, src, selection="ALL", choice="SUGGESTED SUGGESTED", confirm="IMPORT_CANDIDATES"):
        return ["17", *src.splitlines(), "END P21TEST", selection, choice, confirm]

    def existing(self):
        start, end = NOW+timedelta(minutes=20), NOW+timedelta(days=4)
        proposal = p.validate(p.Proposal(p.StandingPolicy(start, end, ((A, frozenset(("working",))),)),
                                         ((A, identity(A)),)))
        return p.State(draft=proposal)

    def test_menu_new_draft_selected_and_save_remains_fresh(self):
        menu, store, api, out = self.setup_menu()
        seq = self.candidate_input(json.dumps(payload((A, B, C, A)), indent=2))
        self.run_menu(menu, seq+["8", "SAVE", "16", "0"])
        proposal = store.state.draft
        self.assertEqual(set(proposal.items()), {A,B,C})
        self.assertEqual(set(proposal.items().values()), {frozenset(("working","review"))})
        self.assertEqual(proposal.policy.expires_at-proposal.policy.not_before, timedelta(days=7))
        self.assertEqual([set(keys) for keys in api.calls], [{A,B,C}]*3)
        self.assertEqual(len(store.writes), 1)
        self.assertIsNone(store.state.known)
        self.assertIsNone(store.state.last_applied)
        joined = "\n".join(out)
        for phrase in ("重複 1件", "初回GET見積り5", "選択対象fresh見積り5", "取込合計見積り10",
                       "保存前fresh見積り5", "GitHub未反映", "未保存", "ローカル案を保存"):
            self.assertIn(phrase, joined)

    def test_existing_keeps_end_events_and_nonselected_closed(self):
        state = self.existing()
        menu, store, api, out = self.setup_menu(state)
        api.overrides[C] = p.Observation(C, identity(C), "閉鎖", "Completed", NOW)
        self.run_menu(menu, self.candidate_input(body((A,B,C)), choice="SUGGESTED KEEP")+["0","DISCARD"])
        self.assertEqual(menu.planner.proposal.items(), {A:frozenset(("working",)), B:frozenset(("working","review"))})
        self.assertEqual(menu.planner.proposal.policy.expires_at, state.draft.policy.expires_at)
        self.assertEqual(menu.planner.proposal.policy.not_before, state.draft.policy.not_before)
        self.assertEqual([set(keys) for keys in api.calls], [{A,B,C}, {B}])
        self.assertEqual(store.writes, [])
        self.assertIn("イベント変更候補", "\n".join(out))
        self.assertIn("既定除外 1件", "\n".join(out))
        self.assertIn("既存共通期限を維持", "\n".join(out))

    def test_closed_requires_explicit_number_and_cancel_keeps_all(self):
        for select in ("ALL", "1"):
            menu, store, api, _ = self.setup_menu()
            api.overrides[A] = p.Observation(A, identity(A), "終了", "Completed", NOW)
            seq = ["17", body(), "END P21TEST", select]
            if select == "1":
                seq += ["1 1", "IMPORT_CANDIDATES", "0", "DISCARD"]
            else:
                seq += ["0"]
            self.run_menu(menu, seq)
            self.assertEqual(menu.planner.proposal is not None, select == "1")
            self.assertEqual(len(api.calls), 2 if select == "1" else 1)
            self.assertEqual(store.writes, [])

    def test_cancel_at_every_step_no_local_mutation(self):
        state = self.existing()
        for seq, expected_reads in (
            (["17", "CANCEL P21TEST"], 0),
            (["17", body((B,)), "END P21TEST", ""], 1),
            (["17", body((B,)), "END P21TEST", "ALL", ""], 1),
            (["17", body((B,)), "END P21TEST", "ALL", "SUGGESTED KEEP", ""], 1),
            (["17", body((B,)), "END P21TEST", "ALL", "SUGGESTED 30"], 1),
        ):
            with self.subTest(seq=seq):
                menu, store, api, _ = self.setup_menu(state)
                self.run_menu(menu, seq+["0"])
                self.assertEqual(menu.planner.staged(), state)
                self.assertEqual(len(api.calls), expected_reads)
                self.assertEqual(store.writes, [])

    def test_reject_bad_inputs_before_get_and_no_raw_output(self):
        for bad in (body().replace(REPO, "evil/x"), body((A,(REPO, A[1],"pr"))),
                    body().replace('"version":1','"version":true'), "CANARY_PRIVATE_COMMAND"):
            menu, store, api, out = self.setup_menu(self.existing())
            self.run_menu(menu, ["17", bad, "END P21TEST", "0"])
            self.assertEqual(api.calls, [])
            self.assertEqual(store.writes, [])
            self.assertNotIn("CANARY_PRIVATE_COMMAND", "\n".join(out))

    def test_partial_or_identity_mismatch_atomic(self):
        for obs in (p.Observation(C, None, code="PUBLIC_UNAVAILABLE"),
                    p.Observation(C, identity(A), "moved", "Open", NOW),
                    p.Observation(C, (identity(C)[0], 0), "bad", "Open", NOW)):
            menu, store, api, out = self.setup_menu(self.existing())
            api.overrides[C] = obs
            self.run_menu(menu, ["17", body((B,C)), "END P21TEST", "0"])
            self.assertEqual(menu.planner.proposal, self.existing().draft)
            self.assertEqual(menu.planner.observations, {})
            self.assertEqual(menu.planner.display_observations, {})
            self.assertEqual(menu.planner.history, {A:identity(A)})
            self.assertEqual(store.writes, [])
            self.assertIsNone(menu.failed_add)
            self.assertIn("全件取込中止", "\n".join(out))

    def test_final_recheck_revision_identity_state_or_failed_atomic(self):
        for obs in (p.Observation(B, identity(B), "題名", "Open", NOW+timedelta(seconds=1)),
                    p.Observation(B, (identity(B)[0],99), "題名", "Open", NOW),
                    p.Observation(B, identity(B), "題名", "Merged", NOW),
                    p.Observation(B, None, code="PUBLIC_RATE_LIMIT", attempted=False)):
            menu, store, api, out = self.setup_menu(self.existing())
            seq = iter(self.candidate_input(body((B,)), choice="SUGGESTED KEEP")+["0"])
            def read(_):
                value = next(seq)
                if value == "IMPORT_CANDIDATES":
                    api.overrides[B] = obs
                return value
            menu.read = read
            self.assertEqual(menu.run(), 0)
            self.assertEqual(len(api.calls), 2)
            self.assertEqual(menu.planner.staged(), self.existing())
            self.assertEqual(store.writes, [])
            self.assertIn("CANDIDATE_RECHECK", "\n".join(out))

    def test_state_changed_and_boundary_expired_after_confirmation(self):
        for change in ("state", "clock"):
            menu, store, api, out = self.setup_menu(self.existing())
            seq = iter(self.candidate_input(body((B,)), choice="1 KEEP")+["0"]+
                       (["DISCARD"] if change=="state" else []))
            def read(_):
                value = next(seq)
                if value == "IMPORT_CANDIDATES":
                    if change == "state":
                        menu.planner.proposal = None
                    else:
                        menu.planner.now = lambda: NOW + timedelta(hours=1)
                return value
            menu.read = read
            self.assertEqual(menu.run(), 0)
            self.assertEqual(len(api.calls), 1)
            self.assertEqual(store.writes, [])
            self.assertIn("CANDIDATE_CHANGED" if change=="state" else "BOUNDARY_EXPIRED", "\n".join(out))

    def test_real_publicmetadata_fixed_get_counts_no_extra_credentials(self):
        opener = Opener()
        api = p.PublicMetadata(opener=opener, now=lambda: NOW)
        menu, store, _, out = self.setup_menu(api=api)
        self.run_menu(menu, self.candidate_input(body((A,B,C)))+["8","SAVE","0"])
        self.assertEqual(len(opener.calls), 15)
        self.assertTrue(all(req.get_method()=="GET" and not req.has_header("Authorization")
                            and req.full_url.startswith("https://api.github.com/repos/")
                            for req,_ in opener.calls))
        self.assertEqual(len(store.writes), 1)

    def test_quota_zero_and_partial_second_batch_preserve_previous(self):
        class LimitedOpener(Opener):
            def open(self, req, timeout):
                result = super().open(req, timeout)
                result.headers = {"X-RateLimit-Limit":"60", "X-RateLimit-Remaining":
                                  str(max(0,3-len(self.calls))), "X-RateLimit-Resource":"core",
                                  "X-RateLimit-Reset":str(int((NOW+timedelta(hours=1)).timestamp()))}
                return result
        opener = LimitedOpener()
        api = p.PublicMetadata(opener=opener, now=lambda: NOW)
        menu, store, _, out = self.setup_menu(api=api)
        self.run_menu(menu, self.candidate_input(body((A,B)))+["0"])
        self.assertEqual(len(opener.calls), 3)
        self.assertIsNone(menu.planner.proposal)
        self.assertEqual(store.writes, [])

    def test_large_batches_quota_stops_without_partial_or_extra_get(self):
        class SixtyOpener(Opener):
            def open(self, req, timeout):
                result = super().open(req, timeout)
                result.headers = {"X-RateLimit-Limit":"60", "X-RateLimit-Remaining":
                                  str(max(0,60-len(self.calls))), "X-RateLimit-Resource":"core",
                                  "X-RateLimit-Reset":str(int((NOW+timedelta(hours=1)).timestamp()))}
                return result
        for size in (30, 100):
            with self.subTest(size=size):
                keys = tuple((REPO if i%2==0 else OTHER, i+1, "issue") for i in range(size))
                opener = SixtyOpener()
                api = p.PublicMetadata(opener=opener, now=lambda: NOW)
                menu, store, _, out = self.setup_menu(api=api)
                if size == 30:
                    # Initial 32GET, remaining28: explicit RECHECK offered
                    # but not selected; required second batch performs 0GET.
                    seq = self.candidate_input(body(keys))+["","0"]
                    count = 32
                else:
                    # Initial unknown quota, first mandatory repository GET
                    # gets 59 <101 remaining needed; stop, no partial import.
                    seq = ["17", body(keys), "END P21TEST", "0"]
                    count = 1
                self.run_menu(menu, seq)
                self.assertEqual(len(opener.calls), count)
                self.assertIsNone(menu.planner.proposal)
                self.assertEqual(menu.planner.history, {})
                self.assertEqual(store.writes, [])

    def test_capacity_and_historical_fence_before_commit(self):
        keys = tuple((REPO, i+1, "issue") for i in range(100))
        policy = p.StandingPolicy(NOW+timedelta(minutes=20), NOW+timedelta(days=2),
                                  tuple((k, frozenset(("working",))) for k in keys))
        old = p.validate(p.Proposal(policy, tuple((k,identity(k)) for k in keys)))
        menu, store, api, out = self.setup_menu(p.State(draft=old))
        self.run_menu(menu, ["17", body((B,)), "END P21TEST", "0"])
        self.assertEqual(api.calls, [])  # same number / other kind
        self.assertEqual(menu.planner.proposal, old)
        self.run_menu(menu, ["17", body((C,)), "END P21TEST", "ALL", "0"])
        self.assertEqual(len(api.calls), 1)
        self.assertEqual(menu.planner.proposal, old)
        self.assertEqual(store.writes, [])

    def test_pasted_empty_line_or_commands_never_become_menu_input(self):
        for malicious in (
            [body((B,)), "", "12", "DISCARD", "10", "3", "SET"],
            ["CANARY_INVALID", "CANCEL", "12", "DISCARD"],
            [" "*(c.MAX_CANDIDATE_BYTES+1), "12", "DISCARD"],
        ):
            with self.subTest(kind=len(malicious)):
                state = self.existing()
                menu, store, api, out = self.setup_menu(state)
                self.run_menu(menu, ["17", *malicious, "END P21TEST", "0"])
                self.assertEqual(menu.planner.staged(), state)
                self.assertEqual(store.writes, [])
                self.assertEqual(api.calls, [])
                self.assertNotIn("CANARY_INVALID", "\n".join(out))
        # Blank lines inside genuine JSON are accepted as data.
        menu, store, api, _ = self.setup_menu()
        src = json.dumps(payload((A,B)), indent=2).replace("],", "],\n\n",1)
        self.run_menu(menu, self.candidate_input(src)+["0","DISCARD"])
        self.assertEqual(set(menu.planner.proposal.items()), {A,B})

    def test_frame_eof_interrupt_or_fake_end_stops_without_mutation(self):
        for exc in (EOFError, KeyboardInterrupt):
            state = self.existing()
            menu, store, api, out = self.setup_menu(state)
            seq = iter(("17", body((B,)), "END FORGED", "12", "DISCARD"))
            def read(_):
                try:
                    return next(seq)
                except StopIteration:
                    raise exc from None
            menu.read = read
            self.assertEqual(menu.run(), 1)
            self.assertEqual(menu.planner.staged(), state)
            self.assertEqual(store.writes, [])
            self.assertEqual(api.calls, [])
            self.assertIn("中断", "\n".join(out))

    def test_estimates_without_network(self):
        for n, r, expected in ((1,1,2),(5,2,7),(10,2,12),(30,2,32),(100,2,102)):
            keys = [(REPO if i%r == 0 else OTHER, i+1, "issue") for i in range(n)]
            self.assertEqual(c.estimate(keys), expected)
            self.assertEqual(c.estimate(keys+keys), expected)


if __name__ == "__main__":
    unittest.main()
