"""P11 independent private witness tests. No real GitHub calls or credentials."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import io
import json
import tempfile
from pathlib import Path
import unittest
from unittest.mock import Mock, patch
import urllib.error

from tools import project_request_ledger as core
from tools import project_request_witness as p
from tools import project_request_worker as worker
from test_project_request_ledger import FakeGit, ANCHOR, D1, D2, fixture_metadata
import test_project_request_worker as wt
from test_project_request_worker import FakeIngress, cfg, envelope, NOW

EPOCH = "f" * 32
TIME = datetime(2026, 12, 28, tzinfo=timezone.utc)


class Pair:
    def __init__(self):
        self.l, self.w = FakeGit(), FakeGit()
        self.w.n = 100_000
        self.book = self.fresh()

    def fresh(self):
        return p.WitnessLedger(self.l, ANCHOR, p.Witness(self.w, ANCHOR,
            ledger_id=1, ledger_anchor=ANCHOR, generation=EPOCH))

    def claim(self, ident=1, run=40, book=None):
        return (book or self.book).claim(ident, D1, run, **fixture_metadata(ident))

    def approval(self, action, book=None):
        l, w = (book or self.fresh()).pair(allow_pending=True)
        return p.Recovery(EPOCH, w.head, l.head, w.pending.planned, w.pending.operation,
                          w.pending.origin_run_id, action, TIME, TIME + timedelta(hours=1))

    def recover(self, action, approval=None, book=None, run=50, ingress=None, clock=lambda: TIME):
        book = book or self.fresh()
        ingress = ingress or Mock(completed_run_before=Mock(return_value=True))
        return book.recover_pending(approval or self.approval(action, book), ingress=ingress,
                                    run_id=run, main_sha="c"*40, clock=clock)

    def advance_log(self):
        return [[x for x in api.writes if x[0]=="advance"] for api in (self.l, self.w)]


class WitnessTests(unittest.TestCase):
    def test_normal_claim_finish_fresh_replay(self):
        pair = Pair()
        self.assertEqual(pair.claim(), "CLAIMED")
        self.assertEqual(pair.book.finish(1, D1, 40, "succeeded"), "FINISHED")
        fresh = pair.fresh()
        self.assertEqual(fresh.unresolved(), ())
        self.assertEqual(fresh.read().terminal[1].state, "succeeded")
        before = pair.advance_log()
        self.assertEqual(pair.claim(book=fresh), "REPLAY_TERMINAL")
        self.assertEqual(pair.advance_log(), before)
        self.assertEqual([len(x) for x in before], [2, 4])

    def test_prepare_failure_before_advance_keeps_both_empty(self):
        pair = Pair()
        pair.w.fail_before_advance = True
        with self.assertRaises(core.LedgerError):
            pair.claim()
        self.assertEqual(pair.advance_log(), [[], []])
        self.assertEqual(pair.fresh().unresolved(), ())

    def test_prepare_response_loss_requires_recovery_and_never_advances_l(self):
        pair = Pair()
        pair.w.fail_after_advance = True
        with self.assertRaises(core.LedgerError):
            pair.claim()
        self.assertEqual(pair.l.tip, ANCHOR)
        fresh = pair.fresh()
        with self.assertRaises(core.LedgerError):
            pair.claim(book=fresh)
        self.assertTrue(pair.recover("abort"))
        self.assertEqual(pair.l.tip, ANCHOR)
        self.assertEqual(pair.fresh().unresolved(), ())

    def test_forged_prepare_never_advances_l_even_with_approval(self):
        pair = Pair()
        # W-only writer chooses a plausible prior run and arbitrary new SHA.
        rec = p.WitnessRecord(1, EPOCH, 1, ANCHOR, ANCHOR, "d"*40, "started", 40, "prepare", request_key=p.request_key(1))
        pair.w.raw_append(rec.path, rec.encode())
        before = list(pair.l.writes)
        with self.assertRaises(core.LedgerError):
            pair.claim(book=pair.fresh())
        with self.assertRaises(core.LedgerError):
            pair.recover("finalize")
        self.assertTrue(pair.recover("abort"))
        self.assertEqual(pair.l.writes, before)

    def test_l_advance_failure_aborts_and_does_not_resume(self):
        pair = Pair()
        pair.l.fail_before_advance = True
        with self.assertRaises(core.LedgerError):
            pair.claim()
        self.assertTrue(pair.recover("abort"))
        self.assertEqual(pair.l.tip, ANCHOR)
        self.assertEqual(pair.fresh().unresolved(), ())

    def test_l_response_loss_finalizes_existing_l_only_and_preserves_orphan(self):
        pair = Pair()
        pair.l.fail_after_advance = True
        with self.assertRaises(core.LedgerError):
            pair.claim()
        before = list(pair.l.writes)
        self.assertTrue(pair.recover("finalize"))
        self.assertEqual(pair.l.writes,before)
        self.assertEqual(pair.fresh().unresolved(), ((1,D1,40),))
        self.assertEqual(pair.claim(book=pair.fresh()), "UNCERTAIN_STARTED")
        self.assertEqual(pair.fresh().abandon(1,D1,recovery_run_id=55), "FINISHED")

    def test_finalize_response_loss_leaves_orphan(self):
        pair = Pair()
        prior = pair.w.advance
        def lose_second(key):
            if len(pair.advance_log()[1]) == 1:
                pair.w.fail_after_advance = True
            prior(key)
        pair.w.advance = lose_second
        with self.assertRaises(core.LedgerError):
            pair.claim()
        self.assertEqual(pair.fresh().unresolved(), ((1,D1,40),))

    def test_l_only_rollback_and_w_only_rollback_detected_fresh(self):
        for which in ("l", "w"):
            with self.subTest(which=which):
                pair = Pair()
                pair.claim()
                pair.book.finish(1,D1,40,"succeeded")
                getattr(pair,which).tip = ANCHOR
                before = pair.advance_log()
                with self.assertRaises(core.LedgerError):
                    pair.claim(2,book=pair.fresh())
                self.assertEqual(pair.advance_log(),before)

    def test_l_only_valid_append_not_witnessed(self):
        pair = Pair()
        core.Ledger(pair.l,ANCHOR).claim(1,D1,40,**fixture_metadata(1))
        with self.assertRaises(core.LedgerError):
            pair.fresh().unresolved()

    def test_w_wrong_epoch_sequence_id_or_anchor_fail(self):
        for change in ({"epoch":"a"*32},{"sequence":2},{"ledger_id":9},{"ledger_anchor":"c"*40}):
            with self.subTest(change=change):
                pair = Pair()
                rec = replace(p.WitnessRecord(1,EPOCH,1,ANCHOR,ANCHOR,"d"*40,"started",40,"prepare",request_key=p.request_key(1)),**change)
                pair.w.raw_append(rec.path,rec.encode())
                with self.assertRaises(core.LedgerError):
                    pair.fresh().pair(allow_pending=True)

    def test_recovery_exact_binding_expiry_origin_and_replay(self):
        pair = Pair()
        pair.l.fail_before_advance = True
        with self.assertRaises(core.LedgerError):
            pair.claim()
        approval = pair.approval("abort")
        before = pair.advance_log()
        for change in ({"epoch":"a"*32},{"ledger_head":"c"*40},{"witness_head":"c"*40},
                       {"planned_commit":"c"*40},{"operation":"stale"},{"origin_run_id":99},
                       {"action":"finalize"},{"expires_at":TIME}):
            with self.subTest(change=change), self.assertRaises(core.LedgerError):
                pair.recover("abort",replace(approval,**change))
        for ingress in (Mock(completed_run_before=Mock(return_value=False)),
                        Mock(completed_run_before=Mock(side_effect=RuntimeError()))):
            with self.assertRaises(Exception):
                pair.recover("abort",approval,ingress=ingress)
        with self.assertRaises(core.LedgerError):
            pair.recover("abort",approval,run=40)
        self.assertEqual(pair.advance_log(),before)
        ingress = Mock(completed_run_before=Mock(return_value=True))
        self.assertTrue(pair.recover("abort",approval,ingress=ingress))
        ingress.completed_run_before.assert_called_once_with(40,TIME)
        with self.assertRaises(core.LedgerError):
            pair.recover("abort",approval)

    def test_w_only_rollback_of_abort_is_documented_limit_without_l_or_project_write(self):
        pair = Pair()
        pair.l.fail_before_advance = True
        with self.assertRaises(core.LedgerError):
            pair.claim()
        approval = pair.approval("abort")
        pair.recover("abort",approval)
        pair.w.tip = approval.witness_head
        before = list(pair.l.writes)
        # W-only abort rollback can replay W-only abort while owner approval
        # remains. No L update or ability to execute Project is created.
        pair.recover("abort",approval)
        self.assertEqual(pair.l.writes,before)

    def test_concurrent_prepare_rejects_loser(self):
        pair = Pair()
        pair.w.interleave = lambda: pair.claim(2,41,book=pair.fresh())
        with self.assertRaises(core.LedgerError):
            pair.claim()
        self.assertEqual(set(pair.fresh().read().started), {2})

    def test_w_checkpoint_rejects_old_valid_prefix(self):
        pair = Pair()
        pair.claim()
        pair.book.finish(1,D1,40,"succeeded")
        head = pair.w.tip
        pair.w.tip = ANCHOR
        pair.l.tip = ANCHOR
        fresh = pair.fresh()
        fresh.witness.checkpoint = head
        with self.assertRaises(core.LedgerError):
            fresh.unresolved()

    def test_capacity_fresh_l_and_w_boundary_zero_mutations(self):
        for lcap,wcap in ((0,6),(1,6),(2,0),(2,1),(2,2),(2,3),(2,4),(2,5)):
            with self.subTest(lcap=lcap,wcap=wcap):
                pair = Pair()
                with patch.object(core,"MAX_HISTORY",lcap),patch.object(p,"MAX_WITNESS_HISTORY",wcap):
                    with self.assertRaises(core.LedgerError):
                        pair.claim()
                    self.assertEqual((pair.l.writes,pair.w.writes), ([], []))
                    self.assertEqual(pair.fresh().unresolved(), ())

    def test_capacity_exact_six_slots_terminal_abort_then_abandon(self):
        pair = Pair()
        with patch.object(core,"MAX_HISTORY",2),patch.object(p,"MAX_WITNESS_HISTORY",6):
            pair.claim()
            pair.l.fail_before_advance=True
            with self.assertRaises(core.LedgerError):
                pair.book.finish(1,D1,40,"succeeded")
            self.assertTrue(pair.recover("abort"))
            self.assertEqual(pair.fresh().abandon(1,D1,recovery_run_id=60),"FINISHED")
            fresh=pair.fresh()
            self.assertEqual(fresh.unresolved(),())
            self.assertEqual(len(fresh.witness.read().ancestry)-1,6)
            before=pair.advance_log()
            self.assertEqual(pair.claim(book=fresh),"REPLAY_TERMINAL")
            with self.assertRaises(core.LedgerError):
                pair.claim(2,book=fresh)
            self.assertEqual(pair.advance_log(),before)

    def test_repeated_abandon_interruption_finite_safe_exhaustion(self):
        pair=Pair()
        with patch.object(p,"MAX_WITNESS_HISTORY",6):
            pair.claim()
            for run in (51,52):
                pair.l.fail_before_advance=True
                with self.assertRaises(core.LedgerError):
                    pair.fresh().abandon(1,D1,recovery_run_id=run)
                self.assertTrue(pair.recover("abort",run=run+100))
            before=pair.advance_log()
            with self.assertRaises(core.LedgerError):
                pair.fresh().abandon(1,D1,recovery_run_id=53)
            self.assertEqual(pair.advance_log(),before)
            self.assertEqual(pair.fresh().unresolved(),((1,D1,40),))

    def test_stale_receipt_two_slots_and_no_claim(self):
        pair=Pair()
        # Same target as old request with later time, but smaller ID -> stale.
        pair.book.claim(10,D1,40,**fixture_metadata(1))
        pair.book.finish(10,D1,40,"succeeded")
        with patch.object(p,"MAX_WITNESS_HISTORY",5):
            before=(list(pair.l.writes),list(pair.w.writes))
            with self.assertRaises(core.LedgerError):
                pair.book.claim(1,D1,41,**fixture_metadata(1))
            self.assertEqual((pair.l.writes,pair.w.writes),before)
        with patch.object(p,"MAX_WITNESS_HISTORY",6),patch.object(core,"MAX_HISTORY",3):
            self.assertEqual(pair.book.claim(1,D1,41,**fixture_metadata(1)),"STALE_ORDER")
            self.assertEqual(pair.fresh().read().terminal[1].state,"stale")

    def test_actual_git_transport_both_private_histories(self):
        from bench_project_request_witness import LocalFixture, witness_fixture, run
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            (root/"l").mkdir(); (root/"w").mkdir()
            ledger=LocalFixture(root/"l",2)
            witness=witness_fixture(root/"w",ledger)
            idle=run(ledger,witness,2,"idle")
            self.assertEqual((idle["l_rest"],idle["w_rest"],idle["fetches"]),(6,6,2))
            new=run(ledger,witness,2,"new")
            self.assertEqual(new["fetches"],8)

    def test_pending_recovery_ref_response_failure_and_retry(self):
        for advanced in (False,True):
            pair=Pair()
            pair.l.fail_before_advance=True
            with self.assertRaises(core.LedgerError):
                pair.claim()
            approval=pair.approval("abort")
            if advanced:
                pair.w.fail_after_advance=True
            else:
                pair.w.fail_before_advance=True
            with self.assertRaises(core.LedgerError):
                pair.recover("abort",approval)
            if advanced:
                self.assertEqual(pair.fresh().unresolved(),())
                with self.assertRaises(core.LedgerError):
                    pair.recover("abort",approval)
            else:
                self.assertTrue(pair.recover("abort",approval))
            self.assertEqual(pair.l.tip,ANCHOR)

    def test_private_ref_missing_fails_without_project(self):
        for which in ("l","w"):
            pair=Pair()
            getattr(pair,which).tip=None
            factory=Mock()
            with self.assertRaises(core.LedgerError):
                worker.process(FakeIngress([envelope(101)]),pair.fresh(),factory,cfg(),clock=lambda:NOW)
            factory.assert_not_called()
            self.assertEqual((pair.l.writes,pair.w.writes),([],[]))

    def test_w_blob_tamper_and_self_consistent_tree_extra_path_rejected(self):
        pair=Pair()
        pair.claim()
        w=pair.w
        tree=w.trees[w.commits[w.tip].tree]
        blob=tree["requests/1/terminal.json"]
        saved=w.blobs[blob]
        w.blobs[blob]=saved.replace(b'"started"',b'"stale"')
        with self.assertRaises(core.LedgerError):
            pair.fresh().read()
        w.blobs[blob]=saved
        tree["extra"]=blob
        with self.assertRaises(core.LedgerError):
            pair.fresh().read()

    def test_dangling_object_failures_do_not_write_any_ref(self):
        for which,operation in (("l","create_tree"),("l","create_commit"),
                                ("w","create_tree"),("w","create_commit")):
            pair=Pair()
            api=getattr(pair,which)
            prior=getattr(api,operation)
            def fail(*args,**kwargs):
                prior(*args,**kwargs)
                raise core.LedgerError("LOST")
            with patch.object(api,operation,side_effect=fail), self.assertRaises(core.LedgerError):
                pair.claim()
            self.assertEqual(pair.advance_log(),[[],[]])
            self.assertEqual(pair.fresh().unresolved(),())


class ConfigTests(unittest.TestCase):
    def test_modes_fail_closed(self):
        base={"PROJECT_REQUEST_LEDGER_ISOLATED":"true"}
        for env in (base,base|{"PROJECT_REQUEST_LEDGER_MODE":"unknown"},
                    base|{"PROJECT_REQUEST_LEDGER_MODE":"free-private-witness"},
                    base|{"PROJECT_REQUEST_LEDGER_MODE":"free-private-witness",
                          "PROJECT_REQUEST_LEDGER_FREE_RISK_ACCEPTED":"true",
                          "PROJECT_REQUEST_LEDGER_PROTECTED":"true"}):
            with self.subTest(env=env),self.assertRaises(core.LedgerError):
                core.ledger_mode(env)
        self.assertEqual(core.ledger_mode(base|{"PROJECT_REQUEST_LEDGER_PROTECTED":"true"}),"ruleset")
        self.assertEqual(core.ledger_mode(base|{"PROJECT_REQUEST_LEDGER_MODE":"free-private-witness",
                "PROJECT_REQUEST_LEDGER_FREE_RISK_ACCEPTED":"true"}),"free-private-witness")

    def test_cross_access_probes_fail_closed_without_secret_output(self):
        env={"PROJECT_REQUEST_LEDGER_TOKEN":"L","PROJECT_REQUEST_WITNESS_TOKEN":"W",
             "GITHUB_TOKEN":"G","PROJECT_TOKEN":"P"}
        def response(req,timeout):
            raise urllib.error.HTTPError(req.full_url,404,"missing",{},io.BytesIO())
        opener=Mock(open=Mock(side_effect=response))
        p.verify_writer_separation(env,opener=opener)
        self.assertEqual(opener.open.call_count,6)
        for code in (403,401,429,302,500):
            opener=Mock(open=Mock(side_effect=urllib.error.HTTPError("https://api.github.com",code,"secret",{},io.BytesIO())))
            with self.subTest(code=code),self.assertRaises(core.LedgerError):
                p.verify_writer_separation(env,opener=opener)
        opener=Mock(open=Mock(return_value=io.BytesIO()))
        with self.assertRaisesRegex(core.LedgerError,"WITNESS_TOKEN_CROSS_ACCESS"):
            p.verify_writer_separation(env,opener=opener)

    def test_witness_api_identity_is_fixed_private_repo(self):
        api=p.GitHubWitnessAPI("synthetic-w",12)
        valid={"id":12,"full_name":p.WITNESS_REPOSITORY,"private":True,"visibility":"private"}
        for bad in ({"id":13},{"full_name":core.REPOSITORY},{"private":False},{"visibility":"public"}):
            with patch.object(api,"_raw_call",return_value=(valid|bad,None)):
                with self.assertRaises(core.LedgerError):
                    api._verify_repository()
        with patch.object(api,"_raw_call",return_value=(valid,None)):
            api._verify_repository()

    def test_free_mode_secrets_are_all_distinct(self):
        env={"PROJECT_REQUEST_LEDGER_ISOLATED":"true","PROJECT_REQUEST_LEDGER_MODE":"free-private-witness",
             "PROJECT_REQUEST_LEDGER_FREE_RISK_ACCEPTED":"true",
             "PROJECT_REQUEST_LEDGER_REPOSITORY_ID":"1","PROJECT_REQUEST_WITNESS_REPOSITORY_ID":"2",
             "PROJECT_REQUEST_LEDGER_TOKEN":"L","PROJECT_REQUEST_WITNESS_TOKEN":"W",
             "PROJECT_REQUEST_LEDGER_ANCHOR":ANCHOR,"PROJECT_REQUEST_WITNESS_ANCHOR":ANCHOR,
             "PROJECT_REQUEST_WITNESS_EPOCH":EPOCH}
        ledger=core.Ledger.from_env(env)
        self.assertIsInstance(ledger,p.WitnessLedger)
        ledger.close()
        for bad in ({"PROJECT_REQUEST_WITNESS_TOKEN":"L"},{"PROJECT_REQUEST_WITNESS_REPOSITORY_ID":"1"},
                    {"PROJECT_REQUEST_WITNESS_TOKEN":""},{"PROJECT_REQUEST_WITNESS_ANCHOR":""}):
            with self.assertRaises(core.LedgerError):
                core.Ledger.from_env(env|bad)

    def test_recovery_only_worker_no_project_or_scan(self):
        context=wt.ContextTests()
        context.setUp()
        pair=Pair()
        pair.l.fail_before_advance=True
        with self.assertRaises(core.LedgerError):
            pair.claim()
        approval=pair.approval("abort")
        raw={**approval.__dict__,"version":1,"not_before":TIME.isoformat().replace("+00:00","Z"),
             "expires_at":(TIME+timedelta(hours=1)).isoformat().replace("+00:00","Z")}
        self.assertEqual(p.Recovery.parse(json.dumps(raw)),approval)
        ingress=Mock(completed_run_before=Mock(return_value=True))
        factory=Mock(side_effect=AssertionError("Project access forbidden"))
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/"event.json"
            path.write_text(json.dumps(context.event),encoding="utf-8")
            env=context.env | {"GITHUB_EVENT_PATH":str(path),"GITHUB_TOKEN":"G",
                "PROJECT_TOKEN":"P","PROJECT_REQUEST_LEDGER_TOKEN":"L","PROJECT_REQUEST_WITNESS_TOKEN":"W",
                "PROJECT_REQUEST_LEDGER_ISOLATED":"true","PROJECT_REQUEST_LEDGER_MODE":"free-private-witness",
                "PROJECT_REQUEST_LEDGER_FREE_RISK_ACCEPTED":"true","PROJECT_REQUEST_WITNESS_RECOVERY":json.dumps(raw)}
            with patch.object(worker,"process",side_effect=AssertionError("scan forbidden")):
                self.assertEqual(worker.main(env=env,ledger_factory=lambda *_:pair.fresh(),
                    ingress_factory=lambda *_:ingress,api_factory=factory,clock=lambda:TIME,
                    separation_check=lambda *_:None,output=lambda *_:None),1)
                self.assertEqual(worker.main(env=env|{"GITHUB_EVENT_NAME":"workflow_dispatch"},
                    ledger_factory=lambda *_:pair.fresh(),ingress_factory=lambda *_:ingress,
                    api_factory=factory,clock=lambda:TIME,separation_check=lambda *_:None,
                    output=lambda *_:None),0)
        factory.assert_not_called()
        self.assertEqual(pair.l.tip,ANCHOR)

    def test_pair_is_rechecked_after_claim_before_project(self):
        pair=Pair()
        ingress=FakeIngress([envelope(101)])
        factory=Mock()
        verify=pair.book.verify_claim
        def rollback_w(*args):
            pair.w.tip=ANCHOR
            verify(*args)
        with patch.object(pair.book,"verify_claim",side_effect=rollback_w):
            with self.assertRaises(worker.Rejected):
                worker.process(ingress,pair.book,factory,cfg(),clock=lambda:NOW)
        factory.assert_not_called()

    def test_pair_rechecked_after_revision_guard_before_executor(self):
        pair=Pair()
        ingress=FakeIngress([envelope(101)])
        executor=Mock()
        def read_revision(api,request,created_at):
            pair.w.tip=ANCHOR
            return request
        with self.assertRaises(worker.Rejected):
            worker.process(ingress,pair.book,Mock(),cfg(),clock=lambda:NOW,
                           executor=executor,revision_guard=read_revision)
        executor.assert_not_called()

    def test_crash_before_project_never_calls_factory(self):
        pair=Pair()
        pair.w.fail_after_advance=True
        ingress=FakeIngress([envelope(101)])
        factory=Mock()
        with self.assertRaises(core.LedgerError):
            worker.process(ingress,pair.book,factory,cfg(),clock=lambda:NOW)
        factory.assert_not_called()


if __name__ == "__main__":
    unittest.main()
