"""P10 synthetic fixtures only: no GitHub credentials or real API calls."""
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
import hashlib
import io
import json
import os
import subprocess
import urllib.error
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch, Mock

from tools import projectctl as ctl
from tools import project_result_reader as rd
from tools import project_result_client as cl
from tools import project_request_ledger as l
from tools import project_request_witness as w
from tools import project_api as pa
from tools.project_request_ingress import IngressConfig, parse_request, IngressError
from test_projectctl import Clock, NOW, REV, INTAKE, IID, ROOT, FakeGh, request, approval
from test_project_request_witness import Pair,EPOCH
from test_project_request_ledger import ANCHOR,D1,D2
from test_project_api import FakeGitHub,content


def digest(c):
    return hashlib.sha256(c["body"].encode("utf-8")).hexdigest()


def parsed(c):
    return parse_request(c,IngressConfig(ctl.REPO_ID,INTAKE,IID),NOW)


def binding(c=None):
    return rd.receipt_binding(parsed(c or request(apply=False)))


def metadata(e):
    q=e.request
    return dict(target_key=l.target_key(q.repository,q.kind,q.number),
                request_created_at=l.canonical_created_at(e.created_at),apply=q.apply)


class PublicGh(FakeGh):
    def get(self,endpoint,*,timeout=45):
        if endpoint.startswith(ROOT+"/issues/comments/"):
            self.calls.append(endpoint)
            ident=int(endpoint.rsplit("/",1)[-1])
            for c in self.comments:
                if c["id"]==ident:
                    return deepcopy(c)
            raise ctl.Stop("NOT_FOUND")
        if endpoint.startswith(ROOT+"/actions/runs/"):
            ident=int(endpoint.rsplit("/",1)[-1])
            return dict(id=ident,repository=dict(id=ctl.REPO_ID,full_name=ctl.REPOSITORY),
                head_branch="main",head_sha="a"*40,actor=dict(id=ctl.OWNER_ID),run_attempt=1,path=".github/workflows/project-requests.yml",
                event="schedule",status="completed",conclusion="success")
        return super().get(endpoint,timeout=timeout)


class MemoryFloor:
    def __init__(self, pair):
        self.value=dict(ledger=ANCHOR,witness=ANCHOR)
        self.config=SimpleNamespace(ledger_checkpoint=ANCHOR,witness_checkpoint=ANCHOR)
        self.count=0
    def advance(self, ls, ws):
        assert self.value["ledger"] in ls.ancestry and self.value["witness"] in ws.ancestry
        self.value=dict(ledger=ls.head,witness=ws.head)
        self.count+=1


class Verification(unittest.TestCase):
    def setup_book(self, state=None, *, apply=True):
        e=parsed(request(apply=apply))
        pair=Pair()
        if state is not None:
            pair.book.claim(e.comment_id,e.digest,40,**metadata(e))
            if state=="abandoned":
                pair.book.abandon(e.comment_id,e.digest,recovery_run_id=55)
            elif state!="started":
                pair.book.finish(e.comment_id,e.digest,40,state)
        return pair,e,MemoryFloor(pair)

    def inspect(self,pair,e,floor,**kw):
        before=tuple(map(list,(pair.l.writes,pair.w.writes)))
        r=rd.observe(pair.fresh(),floor,e.comment_id,e.digest,e,**kw)
        self.assertEqual(before,(pair.l.writes,pair.w.writes))
        return r

    def test_all_normal_terminal_and_started_or_absent(self):
        for state,apply,expected in (("succeeded",True,"succeeded"),("previewed",False,"previewed"),
            ("failed",False,"failed"),("abandoned",True,"abandoned"),("started",True,"started"),
            (None,True,"absent")):
            with self.subTest(state=state):
                p,e,f=self.setup_book(state,apply=apply)
                r=self.inspect(p,e,f)
                self.assertEqual(r["receipt"],expected)
                self.assertEqual(r["hold"],"orphan" if state=="started" else "none")
                if state:
                    self.assertEqual(r["identity"],"exact")
                    self.assertIs(r["apply"],apply)
                cl.validate_result(r)

    def test_stale_abort_prepare_and_corrupt_history(self):
        p,e,f=self.setup_book(None)
        p.book.claim(e.comment_id+1,D1,41,**metadata(e))
        p.book.finish(e.comment_id+1,D1,41,"succeeded")
        self.assertEqual(p.book.claim(e.comment_id,e.digest,40,**metadata(e)),"STALE_ORDER")
        self.assertEqual(self.inspect(p,e,f)["receipt"],"stale")
        p,e,f=self.setup_book(None)
        p.l.fail_before_advance=True
        with self.assertRaises(l.LedgerError):
            p.book.claim(e.comment_id,e.digest,40,**metadata(e))
        self.assertEqual(self.inspect(p,e,f)["hold"],"witness_pending")
        p.recover("abort")
        self.assertEqual(self.inspect(p,e,f)["receipt"],"aborted")
        p,e,f=self.setup_book("started")
        p.l.fail_after_advance=True
        with self.assertRaises(l.LedgerError):
            p.book.finish(e.comment_id,e.digest,40,"succeeded")
        r=self.inspect(p,e,f)
        self.assertEqual((r["receipt"],r["hold"]),("unverified","witness_pending"))
        p,e,f=self.setup_book("succeeded")
        self.inspect(p,e,f)
        p.l.tip=ANCHOR
        self.assertEqual(self.inspect(p,e,f)["hold"],"inconsistent")

    def test_digest_only_and_metadata_mismatch_not_full_proof(self):
        p,e,f=self.setup_book("succeeded")
        r=rd.observe(p.fresh(),f,e.comment_id,e.digest,None)
        self.assertEqual((r["receipt"],r["identity"]),("succeeded","digest_only"))
        r=rd.observe(p.fresh(),f,e.comment_id,D2,e)
        self.assertEqual((r["receipt"],r["identity"]),("unverified","mismatch"))
        for altered in (replace(e,request=replace(e.request,number=52)),
                        replace(e,request=replace(e.request,apply=False)),
                        replace(e,created_at=e.created_at+timedelta(seconds=1))):
            self.assertEqual(self.inspect(p,altered,f)["identity"],"mismatch")

    def test_other_orphan_and_simultaneous_rollback_floor(self):
        p,e,f=self.setup_book("succeeded")
        p.book.claim(222,D1,42,**{**metadata(e),"target_key":l.target_key(ctl.REPOSITORY,"issue",52)})
        r=self.inspect(p,e,f)
        self.assertEqual((r["receipt"],r["hold"]),("succeeded","orphan"))
        p.l.tip=p.w.tip=ANCHOR
        self.assertEqual(self.inspect(p,e,f)["hold"],"inconsistent")

    def test_read_only_transport_boundaries(self):
        api=rd.ReadAPI(l.REPOSITORY,l.BRANCH,1,"synthetic")
        self.assertFalse(hasattr(api,"create_commit"))
        self.assertFalse(hasattr(api,"advance"))
        with self.assertRaises(rd.ReaderError):
            api._get("/etc/passwd")
        client=rd.ReadProjectClient("synthetic")
        with self.assertRaises(rd.ReaderError):
            client.call(pa.UPDATE_QUERY,{},mutation=True)
        with self.assertRaises(rd.ReaderError):
            client.call("query arbitrary{}",{})
        # Only known query documents can reach existing client transport.
        with patch.object(pa.GraphQLClient,"call",return_value={}) as transport:
            self.assertEqual(client.call(pa.FIELDS_QUERY,{"project":"fixture","cursor":None}),{})
            transport.assert_called_once()

    def test_current_project_compare_and_no_mutation(self):
        c=request(repository="dj-kata/sdvx_helper",number=7,apply=True)
        e=parsed(c)
        q=e.request
        fake=FakeGitHub();fake.raw_content=content(revision=q.expected_revision)
        fake.registered=True
        api=pa.ProjectAPI(fake)
        schema=api.resolve()
        fake.values.update(rd._expected(api.config,schema,q))
        from tools.project_update import _desired
        record=l.Record(e.comment_id,e.digest,40,"succeeded",**metadata(e))
        self.assertEqual(rd.project_current(api,"PROJECT",e,record),"mismatch")
        fake.values.update(_desired(api.config,schema,q,None))
        self.assertEqual(rd.project_current(api,"PROJECT",e,record),"match")
        fake.values["next_step"]="untrusted private text"
        self.assertEqual(rd.project_current(api,"PROJECT",e,record),"mismatch")
        self.assertEqual(fake.writes,[])
        self.assertEqual(rd.project_current(api,"WRONG",e,record),"unavailable")
        self.assertEqual(rd.project_current(None,"PROJECT",e,record),"unavailable")

    def test_durable_floor_identity_and_missing_file_fail_closed(self):
        p,e,f=self.setup_book("succeeded")
        raw=dict(version=1,mode="free-private-witness",ledger_id=1,ledger_anchor=ANCHOR,
                 ledger_checkpoint=ANCHOR,witness_id=2,witness_anchor=ANCHOR,
                 witness_checkpoint=ANCHOR,epoch=EPOCH,credential_provider="prompt",project_id=None)
        cfg=rd.ReaderConfig.parse(raw)
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/"floor.json"
            data=dict(version=1,identity=cfg.identity(),ledger=ANCHOR,witness=ANCHOR)
            path.write_text(json.dumps(data));path.chmod(0o600)
            if os.name == "nt":
                # Owner helper is intentionally WSL/POSIX only. Windows CI
                # exercises the logical observer elsewhere, not POSIX modes.
                with self.assertRaises((AttributeError,rd.ReaderError)):rd.Floor(path,cfg)
                return
            floor=rd.Floor(path,cfg)
            ans=rd.observe(p.fresh(),floor,e.comment_id,e.digest,e)
            self.assertEqual(ans["receipt"],"succeeded")
            self.assertEqual(rd.Floor(path,cfg).value["ledger"],p.l.tip)
            self.assertEqual(rd.Floor(path,cfg).value["witness"],p.w.tip)
            path.unlink()
            with self.assertRaises(OSError):rd.Floor(path,cfg)
            path.write_text(json.dumps(data));path.chmod(0o644)
            with self.assertRaises(rd.ReaderError):rd.Floor(path,cfg)

    def test_bounded_poll_and_timeout_keeps_only_observation(self):
        p,e,f=self.setup_book(None)
        ticks=[0.]
        def sleep(s):ticks[0]+=s
        args=dict(request_id=e.comment_id,digest=e.digest,wait=True)
        ans=rd.poll(p.fresh(),f,args,e,clock=lambda:ticks[0],sleep=sleep)
        self.assertEqual(ans["receipt"],"absent")
        self.assertLess(ticks[0],rd.WAIT_SECONDS)
        self.assertLessEqual(f.count,8)
        self.assertEqual(p.advance_log(),[[],[]])

    def test_wait_reobserves_valid_pending_prepare_without_positive_inference(self):
        p,e,f=self.setup_book(None)
        prepare=rd.result(hold="witness_pending",diagnostic="P10_WITNESS_PREPARE")
        settled=rd.result(binding=binding(),receipt="previewed",identity="exact",hold="none",run_id=40,apply=False,
                          diagnostic="P10_RECEIPT_OBSERVED")
        ticks=[0.]
        def sleep(secs):ticks[0]+=secs
        with patch.object(rd,"observe",side_effect=[prepare,prepare,settled]) as observer:
            answer=rd.poll(p.fresh(),f,dict(request_id=e.comment_id,digest=e.digest,wait=True),e,
                           clock=lambda:ticks[0],sleep=sleep)
        self.assertEqual(observer.call_count,3)
        self.assertEqual(ticks[0],15.)
        self.assertEqual(answer,settled)
        with patch.object(rd,"observe",return_value=prepare):
            answer=rd.poll(p.fresh(),f,dict(request_id=e.comment_id,digest=e.digest,wait=False),e)
        self.assertEqual(answer["hold"],"witness_pending")
        self.assertEqual(p.advance_log(),[[],[]])

    def test_rest_exact_identity_and_read_only_fixed_errors(self):
        opener=Mock()
        repo=dict(id=1,full_name=l.REPOSITORY,private=True,visibility="private",
                  owner=dict(id=ctl.OWNER_ID,login=ctl.OWNER_LOGIN))
        ref=dict(ref="refs/heads/"+l.BRANCH,object=dict(type="commit",sha=ANCHOR))
        from unittest.mock import MagicMock
        def response(v):
            r=MagicMock()
            r.__enter__.return_value=io.BytesIO(json.dumps(v).encode())
            return r
        opener.open.side_effect=[response(repo),response(ref)]
        api=rd.ReadAPI(l.REPOSITORY,l.BRANCH,1,"synthetic",opener=opener)
        self.assertEqual(api.head(),ANCHOR)
        self.assertEqual([c.args[0].get_method() for c in opener.open.call_args_list],["GET","GET"])
        self.assertTrue(all(c.args[0].full_url.startswith("https://api.github.com/repos/"+l.REPOSITORY)
                            for c in opener.open.call_args_list))
        opener.open.side_effect=[response({**repo,"id":2})]
        with self.assertRaisesRegex(rd.ReaderError,"^P10_REPOSITORY_MISMATCH$"):api.head()
        for code,header,expected in ((429,{},"P10_RATE_LIMIT"),(403,{},"P10_PRIVATE_ACCESS_UNAVAILABLE"),
                      (403,{"X-RateLimit-Remaining":"0"},"P10_RATE_LIMIT")):
            opener.open.side_effect=urllib.error.HTTPError("https://example.invalid",code,"PRIVATE_RAW",header,None)
            with self.assertRaisesRegex(rd.ReaderError,"^"+expected+"$"):api.head()

    def test_credential_slots_fixed_and_no_token_in_child_arguments(self):
        cfg=SimpleNamespace(provider="secret-service")
        answer=SimpleNamespace(returncode=0,stdout=b"github_pat_fixture_not_real\n")
        with patch.object(Path,"is_file",return_value=True),patch.object(rd.subprocess,"run",return_value=answer) as run:
            self.assertEqual(rd.read_credential(cfg,"ledger",home=Path("/owner")),"github_pat_fixture_not_real")
            self.assertEqual(run.call_args.args[0],[str(Path("/usr/bin/secret-tool")),"lookup","service","dev-workflow-p10","slot","ledger"])
            self.assertNotIn("github_pat_fixture_not_real",str(run.call_args))
            with self.assertRaises(rd.ReaderError):rd.read_credential(cfg,"untrusted",home=Path("/owner"))
            run.assert_called_once()
        cfg.provider="windows-dpapi"
        with patch.object(Path,"is_file",return_value=True),patch.object(rd,"private_bytes",return_value=b"a"*128),patch.object(rd.subprocess,"run",return_value=answer) as run:
            self.assertEqual(rd.read_credential(cfg,"witness",home=Path("/owner")),"github_pat_fixture_not_real")
            self.assertEqual(run.call_args.kwargs["input"],b"a"*128)
            self.assertIn("ConvertTo-SecureString",run.call_args.args[0][-1])
            self.assertNotIn("github_pat_fixture_not_real",str(run.call_args))

    def test_floor_lock_does_not_allow_second_owner_process(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            if os.name=="nt":
                with self.assertRaises(ImportError):
                    with rd.floor_lock(root):self.fail("unexpected Windows helper lock")
                return
            with rd.floor_lock(root):
                with self.assertRaises(BlockingIOError):
                    with rd.floor_lock(root):self.fail("concurrent helper")
            with rd.floor_lock(root):pass

    def test_dry_run_current_state_expected_not_mutated(self):
        c=request(repository="dj-kata/sdvx_helper",number=7,apply=False)
        e=parsed(c);q=e.request
        fake=FakeGitHub();fake.raw_content=content(revision=q.expected_revision);fake.registered=True
        api=pa.ProjectAPI(fake);schema=api.resolve()
        fake.values.update(rd._expected(api.config,schema,q))
        record=l.Record(e.comment_id,e.digest,40,"previewed",**metadata(e))
        self.assertEqual(rd.project_current(api,schema.id,e,record),"match")
        from tools.project_update import _desired
        fake.values.update(_desired(api.config,schema,q,None))
        self.assertEqual(rd.project_current(api,schema.id,e,record),"mismatch")
        self.assertEqual(fake.writes,[])


class HistoricAndUX(unittest.TestCase):
    def setUp(self):
        self.clock=Clock()
        self.gh=PublicGh(self.clock)
        self.gateway=ctl.Gateway(self.gh)
        self.directory=tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.store=ctl.StateStore(Path(self.directory.name)/"journal")
        self.out=[]

    def phase(self,stage):
        c=request(apply=False)
        self.gh.comments=[c,approval(222,c)]
        pending=dict(request_id=c["id"],digest=digest(c),stage=stage,
                     approval_id=222 if stage=="posted" else None,
                     after_meta=self.gh.metadata if stage!="reserved" else None,
                     expires_at=ctl.stamp(NOW+timedelta(minutes=10)))
        state=dict(version=1,intake=[INTAKE,IID],baseline=deepcopy(self.gh.metadata),attempted=[],pending=pending)
        with self.store.lock():self.store.save(state)
        return state

    def test_25h_7d_long_history_no_reauthorization(self):
        s=self.phase("posted")
        c=self.gh.comments[0]
        for d in (timedelta(hours=25),timedelta(days=7),timedelta(days=365)):
            self.clock.now=NOW+d
            with self.assertRaisesRegex(IngressError,"INGRESS_EXPIRED_OR_FUTURE"):
                parse_request(c,IngressConfig(ctl.REPO_ID,INTAKE,IID),self.clock())
            cc,e,status,aid,history=cl.historical_public(self.gateway,s["pending"],s["intake"],self.clock)
            self.assertEqual(e.digest,s["pending"]["digest"])
            self.assertEqual((status,aid),("verified",222))
            self.assertEqual(self.gh.write_log,[])
        self.gh.comments[0]["updated_at"]=ctl.stamp(NOW)
        self.assertIsNone(cl.historical_public(self.gateway,s["pending"],s["intake"],self.clock)[1])
        self.gh.comments=self.gh.comments[1:]
        self.assertIsNone(cl.historical_public(self.gateway,s["pending"],s["intake"],self.clock)[0])

    def test_nonposted_approval_observed_but_not_promoted(self):
        for stage in ("reserved","secret_written","posted"):
            s=self.phase(stage)
            c,e,status,aid,history=cl.historical_public(self.gateway,s["pending"],s["intake"],self.clock)
            self.assertEqual(status,"verified" if stage=="posted" else "found")
            answer=rd.result(binding=binding(),receipt="previewed",identity="exact",hold="none",project="match",
                             run_id=40,apply=False,diagnostic="P10_RECEIPT_OBSERVED")
            eligible=cl.print_result(self.out.append,s,(answer,status,aid,"success","not_observed","match","verified"),self.clock)
            self.assertEqual(eligible,stage=="posted")
            with self.store.lock():self.assertEqual(self.store.load(),s)

    def test_duplicate_malformed_and_different_digest_approval(self):
        s=self.phase("secret_written")
        self.gh.comments.append(approval(223,self.gh.comments[0]))
        self.assertEqual(cl.historical_public(self.gateway,s["pending"],s["intake"],self.clock)[2],"ambiguous")
        self.gh.comments.pop()
        self.gh.comments[1]["body"]=self.gh.comments[1]["body"].replace(s["pending"]["digest"],D2)
        self.assertEqual(cl.historical_public(self.gateway,s["pending"],s["intake"],self.clock)[2],"ambiguous")

    def test_child_no_private_credential_or_process_env_and_typed_output(self):
        state=self.phase("secret_written")
        response=rd.result(binding=binding(),receipt="previewed",identity="exact",hold="none",
                           project="match",run_id=40,apply=False,diagnostic="P10_RECEIPT_OBSERVED")
        runner=Mock(return_value=SimpleNamespace(returncode=0,stdout=json.dumps(response).encode()))
        client=cl.ResultClient(Path("/reviewed/helper"),Path("/owner"),runner=runner)
        with patch.dict("os.environ",{"GH_TOKEN":"SECRET_NOT_IN_PIPE","PROJECT_TOKEN":"SECRET2"}):
            ans=client.inquire(self.gateway,state,wait=True,clock=self.clock)
        args,kw=runner.call_args
        self.assertNotIn("SECRET_NOT_IN_PIPE",str(kw))
        self.assertNotIn("SECRET2",str(kw))
        self.assertEqual(ans[0]["receipt"],"previewed")
        self.assertEqual(ans[1],"found")
        self.assertEqual(self.gh.write_log,[])
        self.assertFalse(cl.print_result(self.out.append,state,ans,self.clock))

    def test_result_read_only_stage_resume_and_expiration_display(self):
        state=self.phase("secret_written")
        ans=rd.result(binding=binding(),receipt="previewed",identity="exact",hold="none",project="match",
                      run_id=40,apply=False,diagnostic="P10_RECEIPT_OBSERVED")
        mock=Mock()
        mock.inquire.return_value=(ans,"found",222,"success","not_observed","match","verified")
        self.clock.now=NOW+timedelta(days=7)
        c=ctl.Controller(self.gateway,self.store,result_client=mock,clock=self.clock,
                         ask=lambda _:self.fail("unexpected prompt"),output=self.out.append)
        for action in ("result","wait","menu"):
            if action=="menu": c.ask=lambda _: ""
            self.assertEqual(c.run(action),"PENDING")
            with self.store.lock():self.assertEqual(self.store.load(),state)
        self.assertIn("JST","\n".join(self.out))
        self.assertIn("残り：0秒","\n".join(self.out))
        self.assertEqual(self.gh.write_log,[])

    def test_menu_after_approve_waits_then_requires_terminal(self):
        self.gh.comments=[request(apply=False)]
        mock=Mock()
        answer=rd.result(binding=binding(),receipt="previewed",identity="exact",hold="none",project="match",
                         run_id=40,apply=False,diagnostic="P10_RECEIPT_OBSERVED")
        mock.inquire.return_value=(answer,"verified",1001,"success","not_observed","match","verified")
        iterable=iter(["INITIALIZE","APPROVE","TERMINAL"])
        c=ctl.Controller(self.gateway,self.store,result_client=mock,clock=self.clock,
                         ask=lambda _:next(iterable),output=self.out.append)
        self.assertEqual(c.run("menu"),"INITIALIZED")
        self.assertEqual(c.run("menu"),"RESOLVED")
        self.assertEqual([x[0] for x in self.gh.write_log],["grant","post"])
        self.assertEqual(mock.inquire.call_count,2)
        self.assertTrue(mock.inquire.call_args_list[0].kwargs["wait"])
        self.assertFalse(mock.inquire.call_args_list[1].kwargs["wait"])
        with self.store.lock():self.assertIsNone(self.store.load()["pending"])

    def test_normal_result_command_never_resolves_even_if_eligible(self):
        state=self.phase("posted")
        mock=Mock()
        ans=rd.result(binding=binding(),receipt="previewed",identity="exact",hold="none",project="match",
                       run_id=40,apply=False,diagnostic="P10_RECEIPT_OBSERVED")
        mock.inquire.return_value=(ans,"verified",222,"success","not_observed","match","verified")
        c=ctl.Controller(self.gateway,self.store,result_client=mock,clock=self.clock,
                         ask=lambda _:self.fail("unexpected prompt"),output=self.out.append)
        self.assertEqual(c.run("result"),"PENDING")
        with self.store.lock():self.assertEqual(self.store.load(),state)
        self.assertEqual(self.gh.write_log,[])

    def test_response_lost_fresh_runner_observes_without_reposting(self):
        self.gh.comments=[request(apply=False)]
        ctl0=ctl.Controller(self.gateway,self.store,clock=self.clock,
            ask=lambda _: "INITIALIZE",output=self.out.append)
        self.assertEqual(ctl0.run("initialize"),"INITIALIZED")
        ctl0.ask=lambda _: "APPROVE"
        self.gh.post_hook=Mock(side_effect=ctl.Stop("POST_RESPONSE_LOST"))
        with self.assertRaises(ctl.Stop):ctl0.run("approve")
        with self.store.lock():pending=self.store.load()
        self.assertEqual(pending["pending"]["stage"],"secret_written")
        ans=rd.result(binding=binding(),receipt="previewed",identity="exact",hold="none",project="match",
                      run_id=40,apply=False,diagnostic="P10_RECEIPT_OBSERVED")
        child=Mock(return_value=SimpleNamespace(returncode=0,stdout=json.dumps(ans).encode()))
        client=cl.ResultClient(Path("/reviewed/helper"),Path("/owner"),runner=child)
        fresh=ctl.Controller(self.gateway,ctl.StateStore(Path(self.directory.name)/"journal"),
                    result_client=client,clock=self.clock,ask=lambda _: "",output=self.out.append)
        self.assertEqual(fresh.run("menu"),"PENDING")
        with self.store.lock():self.assertEqual(self.store.load(),pending)
        self.assertEqual([w[0] for w in self.gh.write_log],["grant","post"])
        self.assertIn("TERMINAL不可","\n".join(self.out))

    def test_cancellation_timeout_and_malformed_helper_output_no_writes(self):
        state=self.phase("posted")
        for failure in (KeyboardInterrupt(),subprocess.TimeoutExpired("synthetic",180),
                        SimpleNamespace(returncode=0,stdout=b'{"unexpected":"PRIVATE_RAW"}')):
            runner=Mock(side_effect=failure) if isinstance(failure,BaseException) else Mock(return_value=failure)
            client=cl.ResultClient(Path("/reviewed/helper"),Path("/owner"),runner=runner)
            evidence=client.inquire(self.gateway,state,wait=True,clock=self.clock)
            self.assertEqual(evidence[0]["receipt"],"unverified")
            self.assertFalse(cl.print_result(self.out.append,state,evidence,self.clock))
            self.assertNotIn("PRIVATE_RAW","\n".join(self.out))
            with self.store.lock():self.assertEqual(self.store.load(),state)
        self.assertEqual(self.gh.write_log,[])

    def test_terminal_recheck_changed_evidence_preserves_pending(self):
        state=self.phase("posted")
        ans=rd.result(binding=binding(),receipt="previewed",identity="exact",hold="none",project="match",
                  run_id=40,apply=False,diagnostic="P10_RECEIPT_OBSERVED")
        good=(ans,"verified",222,"success","not_observed","match","verified")
        bad=(rd.result(),"verified",222,"success","not_observed","match","verified")
        mock=Mock();mock.inquire.side_effect=[good,bad]
        self.gh.metadata=state["pending"]["after_meta"]
        c=ctl.Controller(self.gateway,self.store,result_client=mock,clock=self.clock,
                    ask=lambda _: "TERMINAL",output=self.out.append)
        with self.assertRaisesRegex(ctl.Stop,"P10_RESOLUTION_RECHECK"):c.run("menu")
        with self.store.lock():self.assertEqual(self.store.load(),state)
        self.assertEqual(self.gh.write_log,[])

    def test_terminal_before_after_exact_evidence_not_just_eligible(self):
        for change,fields in (
            ("mode_receipt_run_project",dict(receipt="succeeded",apply=True,run_id=52,project="not_configured")),
            ("run",dict(run_id=52)),("recovery",dict(recovery_run_id=52)),
            ("project_capability",dict(project="not_configured")),
            ("project_mismatch",dict(project="mismatch")),
            ("global_hold",dict(hold="orphan")),
            ("request_id",dict(binding={**binding(),"request_id":999})),
            ("digest",dict(binding={**binding(),"digest":D2})),
            ("target",dict(binding={**binding(),"number":52})),
            ("revision",dict(binding={**binding(),"revision":ctl.stamp(NOW-timedelta(hours=1))})),
            ("identity",dict(identity="digest_only",binding=None,project="not_evaluated")),
        ):
            with self.subTest(change=change):
                state=self.phase("posted")
                base=rd.result(binding=binding(),receipt="previewed",identity="exact",hold="none",project="match",
                    run_id=40,apply=False,diagnostic="P10_RECEIPT_OBSERVED")
                good=(base,"verified",222,"success","not_observed","match","verified")
                bad=({**base,**fields},*good[1:])
                mock=Mock();mock.inquire.side_effect=[good,bad]
                c=ctl.Controller(self.gateway,self.store,result_client=mock,clock=self.clock,
                                 ask=lambda _: "TERMINAL",output=self.out.append)
                with self.assertRaisesRegex(ctl.Stop,"P10_RESOLUTION_RECHECK"):c.run("menu")
                with self.store.lock():self.assertEqual(self.store.load(),state)
        self.assertEqual(self.gh.write_log,[])

    def test_terminal_approval_metadata_hold_change_and_observation_time(self):
        for index,value in ((1,"ambiguous"),(2,333),(3,"failure"),(4,"active"),(5,"different"),(6,"mismatch")):
            s=self.phase("posted")
            a=rd.result(binding=binding(),receipt="previewed",identity="exact",hold="none",project="match",
                        run_id=40,apply=False,diagnostic="P10_RECEIPT_OBSERVED")
            good=(a,"verified",222,"success","not_observed","match","verified")
            bad=list(good);bad[index]=value
            mock=Mock();mock.inquire.side_effect=[good,tuple(bad)]
            c=ctl.Controller(self.gateway,self.store,result_client=mock,clock=self.clock,ask=lambda _: "TERMINAL",output=self.out.append)
            with self.assertRaisesRegex(ctl.Stop,"P10_RESOLUTION_RECHECK"):c.run("menu")
            with self.store.lock():self.assertEqual(self.store.load(),s)
        s=self.phase("posted")
        good=(a,"verified",222,"success","not_observed","match","verified")
        # observation time (and unrelated L/W head, absent from response) is not a stable binding
        later=({**a,"observed_at":ctl.stamp(NOW+timedelta(seconds=10))},*good[1:])
        mock=Mock();mock.inquire.side_effect=[good,later]
        c=ctl.Controller(self.gateway,self.store,result_client=mock,clock=self.clock,ask=lambda _: "TERMINAL",output=self.out.append)
        self.assertEqual(c.run("menu"),"RESOLVED")
        self.assertEqual(self.gh.write_log,[])

    def test_child_wrong_binding_refused_and_manual_resolve_preserved(self):
        state=self.phase("posted")
        ans=rd.result(binding={**binding(),"number":52},receipt="previewed",identity="exact",hold="none",
                      project="match",run_id=40,apply=False,diagnostic="P10_RECEIPT_OBSERVED")
        wrong_mode={**ans,"binding":binding(),"receipt":"succeeded","apply":True}
        for result in (ans,wrong_mode):
            child=Mock(return_value=SimpleNamespace(returncode=0,stdout=json.dumps(result).encode()))
            client=cl.ResultClient(Path("/reviewed/helper"),Path("/owner"),runner=child)
            evidence=client.inquire(self.gateway,state,wait=False,clock=self.clock)
            self.assertEqual(evidence[0]["receipt"],"unverified")
        seq=iter(("1","TERMINAL"))
        c=ctl.Controller(self.gateway,self.store,result_client=client,clock=self.clock,ask=lambda _:next(seq),output=self.out.append)
        self.assertEqual(c.run("resolve"),"RESOLVED")
        self.assertEqual(child.call_count,1)

    def test_unrelated_validated_ledger_advance_does_not_change_terminal_key(self):
        s=self.phase("posted")
        e=parsed(request(apply=False))
        p=Pair();p.book.claim(e.comment_id,e.digest,40,**metadata(e))
        p.book.finish(e.comment_id,e.digest,40,"previewed")
        f=MemoryFloor(p)
        before=rd.observe(p.fresh(),f,e.comment_id,e.digest,e)
        p.book.claim(987,D1,52,**{**metadata(e),"target_key":l.target_key(ctl.REPOSITORY,"issue",52),"apply":True})
        p.book.finish(987,D1,52,"succeeded")
        after=rd.observe(p.fresh(),f,e.comment_id,e.digest,e)
        wrap=lambda r:(r,"verified",222,"success","not_observed","match","verified")
        self.assertIsNotNone(cl.terminal_evidence_key(s,wrap(before)))
        self.assertEqual(cl.terminal_evidence_key(s,wrap(before)),cl.terminal_evidence_key(s,wrap(after)))

    def test_typed_result_rejects_inconsistent_terminal_or_arbitrary_text(self):
        valid=rd.result(binding=binding(),receipt="previewed",identity="exact",hold="none",project="match",run_id=40,
                        apply=False,diagnostic="P10_RECEIPT_OBSERVED")
        cl.validate_result(valid)
        for change in ({"apply":True},{"hold":"witness_pending"},{"identity":"negative_only"},
                       {"run_id":None},{"project":"raw private text"},{"diagnostic":"raw"},
                       {"unexpected":"raw"}):
            with self.assertRaises(ValueError):cl.validate_result({**valid,**change})
        self.assertEqual(cl.run_observation(self.gateway,40),"success")
        with patch.object(self.gh,"get",return_value={"id":40}):
            self.assertEqual(cl.run_observation(self.gateway,40),"unavailable")


if __name__=="__main__":
    unittest.main()
