"""P10 R7-R10: synthetic readers; no external I/O or credentials."""
from contextlib import contextmanager
from dataclasses import replace
import io
import os
import subprocess
import unittest
from unittest.mock import Mock, patch
from tools import project_result_reader as rd, project_result_client as cl
from tools import project_request_ledger as l, project_request_witness as w
from tools import projectctl as ctl
import test_project_result as fixtures
from test_projectctl import request, NOW
from test_project_request_ledger import ANCHOR, D1

class Races(unittest.TestCase):
    def setup(self,state="started",apply=True):
        return fixtures.Verification().setup_book(state,apply=apply)

    def poll(self,book,e,f,**kw):
        ticks=[0.]
        progress=[]
        def sleep(t): ticks[0]+=t
        ans=rd.poll(book,f,dict(request_id=e.comment_id,digest=e.digest,wait=True),e,
                    clock=lambda:ticks[0],sleep=sleep,progress=progress.append,**kw)
        return ans,ticks[0],progress

    def finish_between(self,state,apply):
        p,e,f=self.setup(apply=apply)
        reader=p.fresh()
        old=reader.witness.read
        executed=[]
        def update():
            if not executed:
                executed.append(True)
                p.book.finish(e.comment_id,e.digest,40,state)
                self.assertEqual(f.count,0)
            return old()
        with patch.object(reader.witness,"read",side_effect=update):
            result,secs,progress=self.poll(reader,e,f)
        self.assertEqual(result["receipt"],state)
        self.assertEqual(result["identity"],"exact")
        self.assertIn("RECHECK",progress)
        self.assertEqual(f.count,1)
        self.assertEqual(secs,1)
        self.assertEqual([len(x) for x in p.advance_log()],[2,4])
        cl.validate_result(result)

    def test_l_before_w_started_to_succeeded(self):
        self.finish_between("succeeded",True)

    def test_l_before_w_started_to_previewed(self):
        self.finish_between("previewed",False)

    def test_stable_mismatch_is_not_retried(self):
        p,e,f=self.setup()
        p.book.finish(e.comment_id,e.digest,40,"succeeded")
        p.l.tip=ANCHOR
        answer,secs,progress=self.poll(p.fresh(),e,f)
        self.assertEqual(answer["hold"],"inconsistent")
        self.assertEqual(secs,0)
        self.assertNotIn("RECHECK",progress)
        self.assertEqual(f.count,0)

    def test_prepare_then_l_then_finalize(self):
        p,e,f=self.setup()
        # Terminal L exists, but W finalize has not advanced: no positive proof.
        p.l.fail_after_advance=True
        with self.assertRaises(l.LedgerError):
            p.book.finish(e.comment_id,e.digest,40,"succeeded")
        book=p.fresh()
        first=rd.observe(book,f,e.comment_id,e.digest,e)
        self.assertEqual(first["hold"],"witness_pending")
        self.assertEqual(f.count,0)
        p.recover("finalize")
        ans=rd.observe(book,f,e.comment_id,e.digest,e)
        self.assertEqual(ans["receipt"],"succeeded")

    def test_project_read_race_discards_old_pair_and_rechecks(self):
        p,e,f=self.setup("succeeded")
        calls=[]
        def project(*args):
            calls.append(1)
            if len(calls)==1:
                # An unrelated request advances while Project is queried.
                self.assertEqual(f.count,0)
                p.claim(999,41)
                p.book.finish(999,D1,41,"succeeded")
            return "match"
        with patch.object(rd,"project_current",side_effect=project):
            ans,secs,progress=self.poll(p.fresh(),e,f)
        self.assertEqual((ans["receipt"],ans["project"]),("succeeded","match"))
        self.assertEqual(len(calls),2)
        self.assertEqual(f.count,1)
        self.assertIn("RECHECK",progress)

    def test_final_head_changes(self):
        p,e,f=self.setup()
        read=p.fresh()
        old_head=p.l.head
        calls=[0]
        def head():
            calls[0]+=1
            if calls[0]==2:
                with patch.object(p.l,"head",side_effect=old_head):
                    p.book.finish(e.comment_id,e.digest,40,"succeeded")
            return old_head()
        with patch.object(p.l,"head",side_effect=head):
            ans,secs,progress=self.poll(read,e,f)
        self.assertEqual(ans["receipt"],"succeeded")
        self.assertIn("RECHECK",progress)

    def test_multiple_conflicts_limit_and_no_advance(self):
        p,e,f=self.setup("succeeded")
        with patch.object(rd,"observe",return_value=rd.result(hold="inconsistent",diagnostic="P10_OBSERVATION_CHANGED")) as obs:
            ans,secs,progress=self.poll(p.fresh(),e,f)
        self.assertEqual(ans["diagnostic"],"P10_OBSERVATION_RETRY_LIMIT")
        self.assertEqual(obs.call_count,4)
        self.assertEqual(secs,7)
        self.assertEqual(f.count,0)
        self.assertEqual(progress.count("RECHECK"),3)

    def test_fetch_race_fences_require_ancestor(self):
        p,e,f=self.setup("succeeded")
        book=p.fresh()
        # Simulate the read transport's specific head/fetch mismatch after
        # seeing a REST head, then a subsequent safe vs forked snapshot.
        for wanted,expected in ((ANCHOR,"succeeded"),("f"*40,"unverified")):
            p.l.fetch_race_heads={wanted}
            with self.subTest(wanted=wanted):
                result=rd.observe(book,f,e.comment_id,e.digest,e)
                self.assertEqual(result["receipt"],expected)
        self.assertEqual(result["diagnostic"],"P10_FLOOR_ROLLBACK")

    def test_fetch_transport_records_rest_head_only_on_exact_race(self):
        api=rd.ReadAPI(l.REPOSITORY,l.BRANCH,1,"synthetic")
        @contextmanager
        def race(api,head):
            raise l.LedgerError("LEDGER_FETCH_HEAD_CHANGED")
            yield
        api.workspace=Mock(reader=race)
        fetched="b"*40
        with patch.object(rd.git,"_local",return_value=fetched.encode()+b"\n") as local:
            with self.assertRaisesRegex(l.LedgerError,"LEDGER_FETCH_HEAD_CHANGED"):
                with api.reader(ANCHOR): pass
        local.assert_called_once()
        self.assertEqual(api.fetch_race_heads,{ANCHOR,fetched})

    def test_both_rollback_and_single_rollback_not_retryable(self):
        for which in ("l","w","both"):
            p,e,f=self.setup("succeeded")
            reader=p.fresh()
            rd.observe(reader,f,e.comment_id,e.digest,e)
            if which in ("l","both"): p.l.tip=ANCHOR
            if which in ("w","both"): p.w.tip=ANCHOR
            answer,secs,progress=self.poll(p.fresh(),e,f)
            self.assertEqual(answer["hold"],"inconsistent")
            self.assertNotIn("RECHECK",progress)
            self.assertEqual(f.count,1)

    def test_read_budget_and_deadline(self):
        ticks=[0.]
        b=rd.ReadBudget(240,clock=lambda:ticks[0])
        for _ in range(b.LIMITS["rest"]):b.use("rest")
        with self.assertRaisesRegex(rd.ReaderError,"P10_READ_BUDGET"):b.use("rest")
        ticks[0]=240
        with self.assertRaisesRegex(rd.ReaderError,"P10_WAIT_TIMEOUT"):b.use("graphql")
        p,e,f=self.setup(None)
        answer,secs,progress=self.poll(p.fresh(),e,f)
        self.assertEqual(answer["diagnostic"],"P10_WAIT_TIMEOUT")
        self.assertEqual(answer["receipt"],"absent")
        self.assertGreaterEqual(secs,180)
        self.assertLess(secs,rd.WAIT_SECONDS)

    def test_nonwait_retries_but_never_polls_unprocessed(self):
        p,e,f=self.setup(None)
        vals=[rd.result(hold="inconsistent",diagnostic="P10_OBSERVATION_CHANGED"),
              rd.result(receipt="absent",hold="none",diagnostic="P10_NO_RECORD_OBSERVED")]
        with patch.object(rd,"observe",side_effect=vals) as ob:
            ans=rd.poll(p.fresh(),f,dict(request_id=e.comment_id,digest=e.digest,wait=False),e,
                        sleep=lambda t:None)
        self.assertEqual(ans["receipt"],"absent")
        self.assertEqual(ob.call_count,2)

    @unittest.skipUnless(os.name=="posix","POSIX progress pipe")
    def test_progress_pipe_rejects_arbitrary_output(self):
        output=[]
        with cl.progress_pipe(output.append) as fd:
            os.write(fd,b"READING\nSECRET_RAW\nPROJECT\n")
        self.assertTrue(any("台帳を検証中" in x for x in output))
        self.assertTrue(any("Project現在値を照合中" in x for x in output))
        self.assertNotIn("SECRET_RAW","".join(output))

    def test_actual_git_fetch_forward_race(self):
        from bench_project_result_reader import measure
        stats=measure(0)
        self.assertEqual(stats["normal_cold"]["git_fetch"],2)
        self.assertEqual(stats["race_cold"]["git_fetch"],3)
        self.assertEqual(stats["race_warm"]["git_fetch"],0)
        self.assertEqual(stats["normal_cold"]["l_rest"],6)
        self.assertEqual(stats["race_cold"]["l_rest"],10)

    def test_graphql_rate_limit_and_permission_no_retries(self):
        import urllib.error
        from tools import project_api as pa
        for code,headers,expected in ((429,{"Retry-After":"120"},"P10_RATE_LIMIT"),
                                      (403,{"Retry-After":"1"},"P10_RATE_LIMIT"),
                                      (403,{},"API_PERMISSION")):
            with self.subTest(code=code,headers=headers):
                opener=Mock()
                opener.open.side_effect=urllib.error.HTTPError("https://api.github.com/graphql",
                                    code,"PRIVATE",headers,None)
                client=rd.ReadProjectClient("synthetic",opener=opener,budget=rd.ReadBudget(60))
                with self.assertRaisesRegex((rd.ReaderError,pa.ProjectError),expected):
                    client.call(pa.PROJECT_QUERY,{"owner":"fixture","number":1})
                self.assertEqual(opener.open.call_count,1)

    def test_fixed_ux_only_resume_warning(self):
        for event in ("review","working","resume"):
            with self.subTest(event=event):
                case=fixtures.HistoricAndUX()
                case.setUp()
                try:
                    c=request() if event=="resume" else request(event=event,expected_action="clear",
                       expected_next_step_code="clear",next_step_code=event)
                    if event!="resume":
                        import json
                        prefix,raw=c["body"].split("\n",1)
                        fields=json.loads(raw)
                        fields.pop("resolved_action")
                        c["body"]=prefix+"\n"+json.dumps(fields,separators=(",",":"))
                    case.gh.comments=[c]
                    inp=iter(["INITIALIZE",""])
                    owner=ctl.Controller(case.gateway,case.store,clock=case.clock,
                                             ask=lambda _:next(inp),output=case.out.append)
                    owner.run("initialize")
                    self.assertEqual(owner.run("approve"),"CANCELLED")
                    self.assertEqual("レビュー指摘による作業再開は、レビュー合格" in "\n".join(case.out),event=="resume")
                    self.assertEqual(case.gh.write_log,[])
                finally:
                    case.doCleanups()

    def test_public_wait_is_supplementary_and_budgeted(self):
        import json
        from types import SimpleNamespace
        case=fixtures.HistoricAndUX()
        case.setUp()
        try:
            state=case.phase("posted")
            answer=rd.result(binding=fixtures.binding(),receipt="previewed",identity="exact",
                             hold="none",project="match",run_id=40,apply=False,
                             diagnostic="P10_RECEIPT_OBSERVED")
            runner=Mock(return_value=SimpleNamespace(returncode=0,stdout=json.dumps(answer).encode()))
            client=cl.ResultClient("/reviewed/helper","/owner",runner=runner)
            progress=[]
            with patch.object(cl,"run_observation",side_effect=["active","success","not_observed"]) as run, \
                 patch.object(cl.time,"sleep"):
                evidence=client.inquire(case.gateway,state,clock=case.clock,wait=True,progress=progress.append)
            self.assertEqual(run.call_count,3)
            self.assertEqual(evidence[3],"success")
            self.assertTrue(any("Actions" in x for x in progress))
            self.assertIsNotNone(cl.terminal_evidence_key(state,evidence))
            with case.store.lock(): self.assertEqual(case.store.load(),state)
            self.assertEqual(case.gh.write_log,[])
            read=cl.PublicRead(case.gh,15,0)
            with self.assertRaisesRegex(ValueError,"P10_PUBLIC_READ_LIMIT"):
                read.get("user")
        finally:
            case.doCleanups()

    def test_multiple_real_forward_races(self):
        p,e,f=self.setup("succeeded")
        book=p.fresh()
        calls=[0]
        def project(*args):
            calls[0]+=1
            if calls[0]<=2:
                ident=900+calls[0]
                p.claim(ident,41+calls[0])
                p.book.finish(ident,D1,41+calls[0],"succeeded")
                self.assertEqual(f.count,0)
            return "match"
        with patch.object(rd,"project_current",side_effect=project):
            ans,secs,progress=self.poll(book,e,f)
        self.assertEqual(ans["receipt"],"succeeded")
        self.assertEqual(calls[0],3)
        self.assertEqual(progress.count("RECHECK"),2)
        self.assertEqual(f.count,1)

    def test_checkpoint_epoch_and_permanent_corruption_no_retry(self):
        for defect in ("checkpoint","epoch","blob"):
            p,e,f=self.setup("succeeded")
            book=p.fresh()
            if defect=="checkpoint":
                book.checkpoint="f"*40
            elif defect=="epoch":
                book.witness.generation="e"*32
            else:
                record=next(iter(p.l.blobs))
                p.l.blobs[record]=b"untrusted"
            ans,secs,progress=self.poll(book,e,f)
            self.assertEqual(ans["hold"],"inconsistent")
            self.assertNotIn("RECHECK",progress)
            self.assertEqual(f.count,0)
