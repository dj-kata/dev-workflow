"""P11 R4-R6 synthetic adversarial regressions."""
from dataclasses import replace
from datetime import timedelta
import io
import json
import unittest
from unittest.mock import Mock, patch

from tools import project_request_worker as worker
from tools import project_request_ledger as core
from tools import project_request_witness as witness
from tools.project_request_ingress import IngressError
from tools.project_api import ProjectAPI
from test_project_api import FakeGitHub
from test_project_request_witness import Pair, TIME, EPOCH
from test_project_request_ledger import D1, D2, ANCHOR, fixture_metadata
from test_project_request_worker import FakeIngress, cfg, envelope, NOW, START


def fixture(mode):
    fake = FakeGitHub()
    fake.registered = True
    fake.values.update(status="status_todo", category="category_task", target="target_now")
    req = envelope(101, mode=mode, event="working", number=7,
                   expected_revision="2026-12-27T00:00:01Z", expected_status="todo",
                   expected_next_step_code="clear", next_step_code="working")
    end = NOW + timedelta(minutes=5)
    policy = worker.StandingPolicy(START,end,((("dj-kata/sdvx_helper",7,"issue"),frozenset({"working"})),))
    config = cfg(policy=policy)
    return fake, req, config, end


class DeadlineTests(unittest.TestCase):
    def test_revision_guard_expiry_individual_and_standing(self):
        for mode in ("individual","standing"):
            with self.subTest(mode=mode):
                fake,req,config,end=fixture(mode)
                pair=Pair()
                now=[NOW]
                def guard(api,request,created):
                    result=worker.bind_private_item_revision(api,request,created)
                    now[0]=end
                    return result
                ok=worker.process(FakeIngress([req]),pair.book,lambda:ProjectAPI(fake),config,
                    clock=lambda:now[0],revision_guard=guard)
                self.assertFalse(ok)
                self.assertEqual(fake.writes,[])
                self.assertEqual(pair.fresh().read().terminal[101].state,"failed")

    def test_expiry_inside_p3_read_before_first_write(self):
        for mode in ("individual","standing"):
            with self.subTest(mode=mode):
                fake,req,config,end=fixture(mode)
                pair=Pair()
                now=[NOW]
                def guard(api,request,created):
                    result=worker.bind_private_item_revision(api,request,created)
                    fake.read_hook=lambda *_:now.__setitem__(0,end)
                    return result
                ok=worker.process(FakeIngress([req]),pair.book,lambda:ProjectAPI(fake),config,
                    clock=lambda:now[0],revision_guard=guard)
                self.assertFalse(ok)
                self.assertEqual(fake.writes,[])
                self.assertEqual(pair.fresh().read().terminal[101].state,"failed")

    def test_expiry_after_first_write_leaves_global_hold(self):
        for mode in ("individual","standing"):
            with self.subTest(mode=mode):
                fake,req,config,end=fixture(mode)
                pair=Pair()
                now=[NOW]
                fake.mutate_hook=lambda *_:now.__setitem__(0,end)
                with self.assertRaises(worker.Rejected):
                    worker.process(FakeIngress([req]),pair.book,lambda:ProjectAPI(fake),config,
                        clock=lambda:now[0])
                self.assertEqual(len(fake.writes),1)
                self.assertEqual(len(pair.fresh().unresolved()),1)
                self.assertEqual(pair.fresh().read().terminal,{})

    def test_zero_write_observation_finishes_after_expiry(self):
        for mode in ("individual","standing"):
            for apply in (False,True):
                with self.subTest(mode=mode,apply=apply):
                    fake,req,config,end=fixture(mode)
                    req=replace(req,request=replace(req.request,apply=apply))
                    if apply:
                        fake.values.update(status="status_in_progress",
                            next_step=ProjectAPI(fake).config.next_steps["working"])
                    pair=Pair()
                    now=[NOW]
                    def guard(api,request,created):
                        result=worker.bind_private_item_revision(api,request,created)
                        fake.read_hook=lambda *_:now.__setitem__(0,end)
                        return result
                    self.assertFalse(worker.process(FakeIngress([req]),pair.book,
                        lambda:ProjectAPI(fake),config,clock=lambda:now[0],revision_guard=guard))
                    self.assertEqual(fake.writes,[])
                    self.assertEqual(pair.fresh().read().terminal[101].state,"failed")

    def test_last_mutation_sent_before_expiry_verified_after(self):
        for mode in ("individual","standing"):
            with self.subTest(mode=mode):
                fake,req,config,end=fixture(mode)
                pair=Pair()
                now=[NOW]
                fake.mutate_hook=lambda _,key:now.__setitem__(0,end) if key=="status" else None
                self.assertTrue(worker.process(FakeIngress([req]),pair.book,lambda:ProjectAPI(fake),
                    config,clock=lambda:now[0]))
                self.assertEqual(len(fake.writes),2)
                self.assertEqual(pair.fresh().read().terminal[101].state,"succeeded")


class RecoveryTests(unittest.TestCase):
    def test_before_ref_expiry_abort_and_finalize(self):
        for action in ("abort","finalize"):
            with self.subTest(action=action):
                pair=Pair()
                if action=="abort":
                    pair.l.fail_before_advance=True
                else:
                    pair.l.fail_after_advance=True
                with self.assertRaises(core.LedgerError):
                    pair.claim()
                approval=pair.approval(action)
                before=pair.advance_log()
                now=[approval.expires_at-timedelta(seconds=1)]
                create=pair.w.create_commit
                def delayed(*args):
                    result=create(*args)
                    now[0]+=timedelta(seconds=2)
                    return result
                with patch.object(pair.w,"create_commit",side_effect=delayed):
                    with self.assertRaises(core.LedgerError):
                        pair.recover(action,approval,clock=lambda:now[0])
                self.assertEqual(pair.advance_log(),before)

    def test_recovery_main_changes_during_object_creation(self):
        for action in ("abort","finalize"):
            with self.subTest(action=action):
                pair=Pair()
                setattr(pair.l,"fail_before_advance" if action=="abort" else "fail_after_advance",True)
                with self.assertRaises(core.LedgerError):
                    pair.claim()
                approval=pair.approval(action)
                before=pair.advance_log()
                ingress=Mock(completed_run_before=Mock(return_value=True))
                create=pair.w.create_commit
                def delayed(*args):
                    result=create(*args)
                    ingress.check_main_head.side_effect=IngressError("stale main")
                    return result
                with patch.object(pair.w,"create_commit",side_effect=delayed):
                    with self.assertRaises(IngressError):
                        pair.recover(action,approval,ingress=ingress,clock=lambda:TIME)
                self.assertEqual(pair.advance_log(),before)

    def test_recovery_l_changes_during_object_creation(self):
        pair=Pair()
        pair.l.fail_before_advance=True
        with self.assertRaises(core.LedgerError):
            pair.claim()
        approval=pair.approval("abort")
        create=pair.w.create_commit
        def delayed(*args):
            result=create(*args)
            # External L write occurs between prepare/abort checks.
            pair.l.advance(approval.planned_commit)
            return result
        before=len(pair.advance_log()[1])
        with patch.object(pair.w,"create_commit",side_effect=delayed):
            with self.assertRaises(core.LedgerError):
                pair.recover("abort",approval)
        self.assertEqual(len(pair.advance_log()[1]),before)

    def test_recovery_success_response_after_expiry_does_not_undo(self):
        for action in ("abort","finalize"):
            with self.subTest(action=action):
                pair=Pair()
                setattr(pair.l,"fail_before_advance" if action=="abort" else "fail_after_advance",True)
                with self.assertRaises(core.LedgerError):
                    pair.claim()
                approval=pair.approval(action)
                before=pair.advance_log()
                now=[approval.expires_at-timedelta(seconds=1)]
                advance=pair.w.advance
                def delayed(*args,**kwargs):
                    result=advance(*args,**kwargs)
                    now[0]+=timedelta(seconds=2)
                    return result
                with patch.object(pair.w,"advance",side_effect=delayed):
                    self.assertTrue(pair.recover(action,approval,clock=lambda:now[0]))
                self.assertEqual(pair.advance_log()[0],before[0])
                self.assertEqual(len(pair.advance_log()[1]),len(before[1])+1)

    def test_actual_rest_guard_fires_after_identity_get_before_patch(self):
        now=[TIME]
        expiry=TIME+timedelta(seconds=1)
        identity={"id":2,"full_name":witness.WITNESS_REPOSITORY,"private":True,"visibility":"private"}
        methods=[]
        class Response(io.BytesIO):
            headers={}
        def open_request(req,timeout):
            methods.append(req.method)
            if req.method=="GET":
                now[0]=expiry
                return Response(json.dumps(identity).encode())
            self.fail("ref PATCH after expiry")
        api=witness.GitHubWitnessAPI("synthetic",2,opener=Mock(open=open_request))
        def guard():
            core.require(now[0] < expiry,"EXPIRED")
        with self.assertRaises(core.LedgerError):
            api.advance("e"*40,before_send=guard)
        self.assertEqual(methods,["GET"])


class AbortReplayTests(unittest.TestCase):
    def test_fresh_scans_individual_and_standing_abort_fence(self):
        for mode in ("individual","standing"):
            with self.subTest(mode=mode):
                fake,req,config,end=fixture(mode)
                pair=Pair()
                pair.l.fail_before_advance=True
                with self.assertRaises(core.LedgerError):
                    worker.process(FakeIngress([req]),pair.book,lambda:ProjectAPI(fake),config,
                        clock=lambda:NOW)
                self.assertTrue(pair.recover("abort"))
                before=pair.advance_log()
                self.assertFalse(worker.process(FakeIngress([req]),pair.fresh(),
                    lambda:ProjectAPI(fake),replace(config,run_id=778),clock=lambda:NOW))
                self.assertEqual(fake.writes,[])
                self.assertEqual(pair.advance_log(),before)
                self.assertFalse(pair.fresh().read().terminal)

    def test_direct_claim_same_id_edited_and_new_id_distinct(self):
        pair=Pair()
        pair.l.fail_before_advance=True
        with self.assertRaises(core.LedgerError):
            pair.claim()
        self.assertTrue(pair.recover("abort"))
        before=(list(pair.l.writes),list(pair.w.writes))
        fresh=pair.fresh()
        self.assertEqual(fresh.claim(1,D2,51,**fixture_metadata(1)),"ABORTED_REQUEST")
        self.assertEqual(fresh.replay_status(1,D2,**fixture_metadata(1)),"ABORTED_REQUEST")
        self.assertEqual((pair.l.writes,pair.w.writes),before)
        self.assertEqual(fresh.claim(2,D1,51,**fixture_metadata(1)),"CLAIMED")

    def test_abort_race_between_claim_read_and_append(self):
        pair=Pair()
        fresh=pair.fresh()
        original=fresh._append_record
        def race(snapshot,record):
            # Same L head; a different worker prepared and aborted this ID.
            pair.l.fail_before_advance=True
            with self.assertRaises(core.LedgerError):
                pair.claim()
            self.assertTrue(pair.recover("abort"))
            before=(list(pair.l.writes),list(pair.w.writes))
            with self.assertRaises(core.LedgerError):
                original(snapshot,record)
            self.assertEqual((pair.l.writes,pair.w.writes),before)
            raise core.LedgerError("race")
        with patch.object(fresh,"_append_record",side_effect=race):
            with self.assertRaises(core.LedgerError):
                fresh.claim(1,D1,51,**fixture_metadata(1))
        self.assertEqual(pair.fresh().claim(1,D1,52,**fixture_metadata(1)),"ABORTED_REQUEST")

    def test_aborted_stale_fence_keeps_original_receipt(self):
        pair=Pair()
        pair.book.claim(10,D1,40,**fixture_metadata(1))
        pair.book.finish(10,D1,40,"succeeded")
        pair.l.fail_before_advance=True
        with self.assertRaises(core.LedgerError):
            pair.book.claim(1,D1,41,**fixture_metadata(1))
        self.assertTrue(pair.recover("abort"))
        before=(list(pair.l.writes),list(pair.w.writes))
        self.assertEqual(pair.fresh().claim(1,D1,51,**fixture_metadata(1)),"ABORTED_REQUEST")
        self.assertEqual(pair.fresh().read().terminal[10].state,"succeeded")
        self.assertEqual((pair.l.writes,pair.w.writes),before)

    def test_w_only_rollback_erased_abort_requires_independent_checkpoint(self):
        pair=Pair()
        pair.l.fail_before_advance=True
        with self.assertRaises(core.LedgerError):
            pair.claim()
        pair.recover("abort")
        checkpoint=pair.w.tip
        pair.w.tip=ANCHOR
        fresh=pair.fresh()
        fresh.witness.checkpoint=checkpoint
        with self.assertRaises(core.LedgerError):
            fresh.unresolved()
        # Without separate checkpoint or owner revocation, this exact
        # W-only rollback is not independently observable. It is not
        # silently claimed as covered by the new fence.
        self.assertEqual(pair.fresh().replay_status(1,D1,**fixture_metadata(1)),"UNKNOWN")

    def test_legacy_w_schema_is_rejected_and_forged_abort_is_denial_only(self):
        pair=Pair()
        rec=witness.WitnessRecord(1,EPOCH,1,ANCHOR,ANCHOR,"d"*40,"started",40,
            "prepare",request_key=witness.request_key(1))
        value=json.loads(rec.encode())
        value.pop("request_key")
        value["schema"]=1
        raw=(json.dumps(value,sort_keys=True,separators=(",",":"))+"\n").encode()
        pair.w.raw_append(rec.path,raw)
        with self.assertRaises(core.LedgerError):
            pair.fresh().unresolved()
        pair=Pair()
        pair.w.raw_append(rec.path,rec.encode())
        pair.recover("abort")
        before=list(pair.l.writes)
        self.assertEqual(pair.fresh().claim(1,D1,60,**fixture_metadata(1)),"ABORTED_REQUEST")
        self.assertEqual(pair.l.writes,before)
        self.assertEqual(pair.fresh().read().terminal,{})

if __name__=="__main__":
    unittest.main()
