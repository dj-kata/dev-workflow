"""B1: local git + synthetic public data only, no credentials, no network."""
import base64
import hashlib
from dataclasses import replace
from datetime import timedelta
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch, Mock

from tools import project_individual_control as b
from tools import projectctl as ctl
from test_projectctl import FakeGh, Clock, NOW, SHA, request, INTAKE, IID

CORE, IIDX = b.NEW
MERGE = "b"*40
HEAD = "c"*40
BASE = "d"*40
START = NOW - timedelta(minutes=25)


def changed(old, name, phase, number):
    return dict(old, **{name: dict(repository_id=b.NEW[name], generation=old[name]["generation"]+1,
                                  phase=phase, control_pr=number,
                                  previous_record_hash=b.digest(old[name]))})


def wire(rows):
    return b.canonical(dict(version=1, repositories=rows)) + b"\n"


def central():
    return dict(full_name=b.CENTRAL, id=b.CENTRAL_ID, private=False)


def pr(number=101, main=MERGE, head=HEAD, when=START):
    return dict(number=number, url=b.API+b.ROOT+"/pulls/"+str(number), merged=True,
                state="closed", merged_at=b.stamp(when), merge_commit_sha=main,
                merged_by=dict(id=b.OWNER_ID, login=b.OWNER),
                head=dict(repo=central(), sha=head), base=dict(repo=central(), ref="main"))


# #79導入時 (c8f1901f) の固定fixture。現行JSON・productionのNEW/initialから生成しない。
G0 = (
    b'{"repositories":{"dj-kata/inf_daken_counter_obsw":{"control_pr":null,"generation":0,'
    b'"phase":"disabled","previous_record_hash":null,"repository_id":612624392},'
    b'"dj-kata/stream_helper_core":{"control_pr":null,"generation":0,"phase":"disabled",'
    b'"previous_record_hash":null,"repository_id":1502753316}},"version":1}\n'
)


def packed(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def successor(before, name, phase, number):
    old = before[name]
    row = dict(old, generation=old["generation"] + 1, phase=phase, control_pr=number,
               previous_record_hash=hashlib.sha256(packed(old)).hexdigest())
    return {**before, name: row}


class ControlGenerations(unittest.TestCase):
    def setUp(self):
        self.zero = json.loads(G0)["repositories"]

    def test_frozen_introduction(self):
        self.assertEqual(hashlib.sha256(G0).hexdigest(),
                         "22bacef36125c4523f88b934d0f24ac6bf4af97c063e0459690b707d3f9a074e")
        self.assertEqual(b.NEW, {name: row["repository_id"] for name, row in self.zero.items()})
        self.assertEqual(b.rows(G0), self.zero)
        self.assertEqual(wire({name: b.initial(name) for name in b.NEW}), G0)

    def check_snapshot(self, raw):
        # 単一版で確定できる条件のみ。直前版との比較はtransition、
        # 実PR番号・親・変更範囲・世代履歴はcheck_proposal/auditの責務。
        current = b.rows(raw)
        self.assertEqual(set(current), set(self.zero))
        self.assertEqual(raw, packed({"repositories": current, "version": 1}) + b"\n")
        numbers = set()
        for name, row in current.items():
            initial = self.zero[name]
            self.assertEqual(set(row), set(initial))
            self.assertEqual(row["repository_id"], initial["repository_id"])
            generation = row["generation"]
            self.assertIs(type(generation), int)
            self.assertGreaterEqual(generation, 0)
            if generation == 0:
                self.assertEqual(row, initial)
                continue
            self.assertIs(type(row["control_pr"]), int)
            self.assertGreater(row["control_pr"], 0)
            self.assertNotIn(row["control_pr"], numbers)
            numbers.add(row["control_pr"])
            self.assertRegex(row["previous_record_hash"], r"^[0-9a-f]{64}\Z")
            self.assertIn(row["phase"], ("disabled", "dry-run", "apply"))
            if generation == 1:
                self.assertEqual(row["phase"], "dry-run")
                self.assertEqual(row["previous_record_hash"], hashlib.sha256(packed(initial)).hexdigest())
            elif generation == 2:
                self.assertIn(row["phase"], ("disabled", "apply"))

    def test_current_document(self):
        raw = b.CONTROL_PATH.read_bytes()
        # Windowsのcheckout変換は、indexの正規LF版との完全一致でのみ許容。
        # LF配布・合成fixtureにはGitも履歴も不要。
        if sys.platform == "win32" and raw.endswith(b"\r\n"):
            indexed = subprocess.check_output(["git", "show", ":" + b.PATH],
                                              cwd=b.CONTROL_PATH.parent.parent)
            self.assertEqual(raw, indexed[:-1] + b"\r\n")
            raw = indexed
        self.check_snapshot(raw)

    def test_snapshot_rejects_noncanonical_bytes(self):
        for raw in (G0.rstrip(), G0 + b"\n", G0.replace(b"\n", b"\r\n"),
                    b" " + G0, G0.replace(b'"version":1', b'"version":1,"version":1')):
            with self.subTest(raw=raw), self.assertRaises((b.ControlError, AssertionError)):
                self.check_snapshot(raw)

    def test_snapshot_rejects_bad_rows(self):
        good = successor(self.zero, CORE, "dry-run", 11)
        for change in (dict(generation=True), dict(generation=-1), dict(phase="apply"),
                       dict(phase="disabled"), dict(control_pr=None), dict(control_pr=0),
                       dict(previous_record_hash=None), dict(previous_record_hash="a"*64),
                       dict(repository_id=612624392)):
            with self.subTest(change=change), self.assertRaises((b.ControlError, AssertionError)):
                self.check_snapshot(wire({**good, CORE: dict(good[CORE], **change)}))
        for rows in ({CORE: good[CORE]}, {**good, "other": good[CORE]},
                     successor(good, IIDX, "dry-run", 11)):
            with self.subTest(rows=rows), self.assertRaises((b.ControlError, AssertionError)):
                self.check_snapshot(wire(rows))

    def test_advance_stop_and_resume(self):
        for name in self.zero:
            for phases in (("dry-run", "disabled", "dry-run", "apply"),
                           ("dry-run", "apply", "disabled", "dry-run", "disabled")):
                before = self.zero
                for number, phase in enumerate(phases, 10):
                    with self.subTest(name=name, phases=phases, number=number):
                        after = successor(before, name, phase, number)
                        self.assertEqual(b.transition(before, after, number), name)
                        self.check_snapshot(wire(after))
                    before = after

    def test_reject_illegal_transition(self):
        dry = successor(self.zero, CORE, "dry-run", 10)
        apply = successor(dry, CORE, "apply", 11)
        for before, after, pr in (
                (self.zero, successor(self.zero, CORE, "apply", 10), 10),
                (dry, successor(dry, CORE, "dry-run", 11), 11),
                (dry, dry, 10), (dry, apply, 12),
                (self.zero, successor(dry, IIDX, "dry-run", 12), 10)):
            with self.subTest(pr=pr, after=after), self.assertRaises(b.ControlError):
                b.transition(before, after, pr)

    def test_reject_invalid_chain(self):
        dry = successor(self.zero, CORE, "dry-run", 10)
        apply = successor(dry, CORE, "apply", 11)
        stopped = successor(apply, CORE, "disabled", 12)
        for change in (dict(generation=4), dict(generation=1), dict(generation=2),
                       dict(repository_id=612624392), dict(control_pr=13),
                       dict(previous_record_hash=dry[CORE]["previous_record_hash"])):
            with self.subTest(change=change), self.assertRaises(b.ControlError):
                b.transition(apply, {**stopped, CORE: dict(stopped[CORE], **change)}, 12)


class Fake(FakeGh):
    def __init__(self, clock):
        super().__init__(clock)
        self.budget = Mock()
        self.budget.ready.return_value = True
        self.rows = changed(changed({r:b.initial(r) for r in b.NEW}, CORE, "dry-run", 100),
                            CORE, "apply", 101)
        self.prs = {101:pr()}
        self.comments = [request(repository=CORE)]
        self.run = dict(id=2, run_attempt=1, head_branch="main", head_sha=SHA,
                        event="issue_comment", path=".github/workflows/project-requests.yml",
                        repository=central(), status="in_progress", created_at=b.stamp(NOW))
        self.extra = []

    def get(self, endpoint, **kw):
        self.extra.append(endpoint)
        if endpoint == b.ROOT+"/commits/"+MERGE:
            return dict(sha=MERGE,parents=[dict(sha=BASE),dict(sha=HEAD)],
                        files=[dict(filename=b.PATH,status="modified",sha="e"*40)])
        if endpoint == b.ROOT+"/actions/runs/2":
            return self.run
        if endpoint.startswith(b.ROOT+"/pulls/"):
            return self.prs[int(endpoint.split("/")[-1])]
        if endpoint == b.ROOT+"/contents/"+b.PATH+"?ref="+self.main:
            return dict(type="file", path=b.PATH, encoding="base64",
                        content=base64.b64encode(wire(self.rows)).decode())
        if endpoint == "repos/"+CORE:
            return dict(full_name=CORE, id=b.NEW[CORE], private=False, visibility="public",
                        owner=dict(id=b.OWNER_ID, login=b.OWNER))
        if endpoint == "repos/"+CORE+"/issues/51":
            return self.issue(51, url=b.API+endpoint, repository_url=b.API+"repos/"+CORE)
        return super().get(endpoint, **kw)


class Approval(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.path = Path(t.name)
        self.clock = Clock()
        self.fake = Fake(self.clock)
        self.store = ctl.StateStore(self.path/"journal")
        self.gateway = ctl.Gateway(self.fake)
        self.notifications = []
        self.cli = ctl.Controller(self.gateway, self.store, clock=self.clock, output=self.notifications.append)
        self.invoke("initialize", "INITIALIZE")
        self.proof = dict(main_sha=SHA, merge_sha=MERGE, base_sha=BASE, head_sha=HEAD, blob_sha="e"*40,
                          merged_at=b.stamp(START), row=self.fake.rows[CORE])
        with self.store.lock():
            b.save(self.store, CORE, dict(proof=self.proof, expiry=None, drained=False))
        self.control = self.path/"fixture"
        self.control.write_bytes(wire(self.fake.rows))

    def invoke(self, action, *answers):
        self.cli.ask = lambda prompt, it=iter(answers): next(it)
        return self.cli.run(action)

    def approve(self):
        self.assertEqual(self.invoke("approve", "APPROVE"), "POSTED_PENDING", self.notifications)
        return self.fake.write_log[-2][1]

    def test_quota_guards(self):
        self.fake.budget.ready.return_value = False
        with self.assertRaises(ctl.Stop):
            self.approve()
        self.assertEqual(self.fake.write_log,[])
        budget=ctl.ApprovalBudget()
        self.assertFalse(budget.ready(1))
        header=(b"HTTP/2 200 OK\nX-Ratelimit-Resource: core\nX-Ratelimit-Remaining: 401\n"
                b"X-RateLimit-Limit: 5000\nX-RateLimit-Reset: 1500\n\n")
        with patch.object(ctl.time,"time",return_value=1000):
            budget.observe(header)
            self.assertTrue(budget.ready(401))
            self.assertFalse(budget.ready(402))
        with patch.object(ctl.time,"time",return_value=1500):
            self.assertFalse(budget.ready(1))
        with patch.object(ctl.time,"time",return_value=1000):
            budget.observe(header.replace(b"1500",b"1501"))
            self.assertFalse(budget.ready(1))

    def test_v2_and_old_v1_and_back(self):
        data = self.approve()
        self.assertEqual(data["version"], 2)
        self.assertEqual(sum("/contents/" in p for p in self.fake.extra), 4)
        self.assertEqual(sum("/pulls/" in p for p in self.fake.extra), 4)
        self.assertEqual(self.invoke("status"), "PENDING")
        with self.assertRaises(ctl.Stop):
            self.approve()
        for ident, repo, version in ((129,b.CENTRAL,1), (130,CORE,2)):
            self.assertEqual(self.invoke("resolve", "1", "TERMINAL"), "RESOLVED")
            with self.store.lock():
                self.assertEqual(self.store.load()["baseline"], self.fake.metadata)
            self.clock.now += timedelta(seconds=5)
            self.fake.comments = [request(ident, repository=repo)]
            self.assertEqual(self.approve()["version"], version)

    def test_expired_v2_does_not_resolve_itself(self):
        self.approve()
        self.clock.now += timedelta(minutes=11)
        self.fake.comments = [request(120)]
        with self.assertRaises(ctl.Stop):
            self.approve()
        self.assertEqual(self.invoke("resolve", "2", "HANDLED"), "RESOLVED")
        self.assertEqual(self.approve()["version"], 1)

    def test_malformed_or_mixed(self):
        data = self.approve()
        for k,v in (("decision","abandon"), ("version",1), ("version",2.0), ("extra",False),
                    ("approvals",[]), ("repository", b.CENTRAL), ("repository_id", b.NEW[IIDX]),
                    ("kind","PR"), ("number",True), ("phase","dry-run"), ("phase","disabled"),
                    ("request_id",False), ("apply",1), ("generation",0), ("digest","z"*64),
                    ("record_hash",1), ("main_sha","0"), ("expires_at",b.stamp(NOW+timedelta(seconds=601)))):
            with self.subTest(k=k,v=v),self.assertRaises(b.ControlError):
                b.GrantV2.parse(json.dumps(dict(data, **{k:v})))
        with self.assertRaises(b.ControlError):
            b.GrantV2.parse('{"version":2,'+json.dumps(data)[1:])

    def test_binding(self):
        grant = b.GrantV2.parse(json.dumps(self.approve()))
        cfg = ctl.IngressConfig(b.CENTRAL_ID, INTAKE, IID)
        env = ctl.parse_new_request(self.fake.comments[0], cfg, NOW)
        approval = ctl.parse_approval(self.fake.comments[-1], cfg, NOW)
        self.assertTrue(grant.allows(env, approval, NOW))
        for attr,value in (("digest","1"*64), ("request_id",4), ("kind","pr"), ("number",101),
                           ("apply",False), ("repository",IIDX)):
            self.assertFalse(replace(grant, **{attr:value}).allows(env, approval, NOW))
        self.assertFalse(grant.allows(env, approval, grant.expires_at))
        self.assertFalse(grant.allows(replace(env, authorization="standing"), approval, NOW))
        self.assertFalse(grant.allows(replace(env, created_at=START), approval, NOW))
        self.assertFalse(grant.allows(env, replace(approval, created_at=env.created_at), NOW))

    def test_run_creation_not_job_start(self):
        grant = b.GrantV2.parse(json.dumps(self.approve()))
        with patch.object(b, "CONTROL_PATH", self.control), patch.object(b.GrantV2, "verify_checkout"):
            grant.validate_live(self.fake.get,SHA,2,self.clock)
            for name, value in (("created_at",b.stamp(START)), ("created_at",b.stamp(START+timedelta(microseconds=5))),
                                ("created_at",b.stamp(START-timedelta(seconds=1))), ("run_attempt",2),
                                ("path","other"), ("head_sha",HEAD), ("head_branch","old"), ("id",3),
                                ("event","push"), ("status","pending")):
                with self.subTest(key=name),patch.dict(self.fake.run,{name:value}),self.assertRaises(b.ControlError):
                    grant.validate_live(self.fake.get,SHA,2,self.clock)
            with self.assertRaises(b.ControlError):
                grant.validate_live(self.fake.get,BASE,2,self.clock)
            self.fake.main = HEAD
            with self.assertRaises(b.ControlError):
                grant.validate_live(self.fake.get,SHA,None,self.clock)

    def test_bad_proofs_do_not_hide_old_candidate(self):
        self.fake.comments.append(request(107))
        for field, value in (("number",1), ("merged",False), ("merged_by",{"login":"unknown"}),
                             ("merge_commit_sha",BASE), ("merged_at",b.stamp(NOW)), ("head",None),
                             ("base", {"ref":"other","repo":central()})):
            with patch.dict(self.fake.prs[101], {field:value}), self.store.lock():
                snap = self.gateway.snapshot(NOW,[],self.store)
                self.assertEqual([x.comment_id for x in snap.candidates], [107])
                self.assertEqual(snap.excluded, (CORE,))

    def test_changed_after_grant_no_post(self):
        self.fake.set_hook = lambda: self.fake.prs.clear()
        with self.assertRaises(ctl.Stop):
            self.approve()
        self.assertEqual(len(self.fake.write_log),1)
        with self.store.lock():
            self.assertEqual(self.store.load()["pending"]["stage"],"secret_written")
            with self.assertRaises(b.ControlError):
                b.rollback_check(self.store,True)

    def test_post_uncertain(self):
        self.fake.post_hook = lambda: (_ for _ in ()).throw(ctl.Stop("API_TRANSIENT"))
        with self.assertRaises(ctl.Stop):
            self.approve()
        self.assertEqual(self.cli.failure_phase, "post")
        with self.store.lock():
            self.assertEqual(self.store.load()["pending"]["stage"],"secret_written")
        self.assertEqual(len(self.fake.write_log),2)

    def test_unknown_grant_or_metadata(self):
        self.fake.set_hook = lambda: (_ for _ in ()).throw(ctl.Stop("GH_FAILED_OR_UNCERTAIN"))
        with self.assertRaises(ctl.Stop):
            self.approve()
        self.assertEqual(self.cli.failure_phase, "secret_setting")
        with self.store.lock():
            self.assertEqual(self.store.load()["pending"]["stage"],"reserved")
        self.assertEqual(len(self.fake.write_log),1)

    def test_metadata_lost(self):
        self.fake.set_hook = lambda: setattr(self.fake,"metadata",None)
        with self.assertRaises(ctl.Stop):
            self.approve()
        with self.store.lock():
            self.assertEqual(self.store.load()["pending"]["stage"],"reserved")
        self.assertEqual(len(self.fake.write_log),1)

    def test_corrupt_floor_blocks_approval(self):
        with self.store.lock():
            b.local_path(self.store, CORE).write_bytes(b"{}")
        self.assertEqual(self.invoke("approve"), "NO_CANDIDATE")
        self.assertEqual(self.fake.write_log, [])

    def test_missing_floor_blocks_approval(self):
        with self.store.lock():
            b.local_path(self.store, CORE).unlink()
        self.assertEqual(self.invoke("approve"), "NO_CANDIDATE")
        self.assertEqual(self.fake.write_log, [])

    def test_mismatched_floor_blocks_approval(self):
        self.fake.rows = changed(self.fake.rows, CORE, "disabled", 102)
        self.assertEqual(self.invoke("approve"), "NO_CANDIDATE")
        self.assertEqual(self.fake.write_log, [])


@unittest.skipUnless(sys.platform.startswith("linux"), "WSL operator history verifier")
class History(unittest.TestCase):
    def git(self,*args):
        return subprocess.check_output(["git",*args],cwd=self.repo,stderr=subprocess.PIPE).decode().strip()

    def commit(self):
        self.git("add","-A")
        self.git("commit","-qm","synthetic")
        return self.git("rev-parse","HEAD")

    def setUp(self):
        t=tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.repo=Path(t.name)/"clone"
        self.repo.mkdir()
        self.git("init","-q","-b","main")
        self.git("config","user.name","Fixture")
        self.git("config","user.email","fake@example.invalid")
        (self.repo/"ordinary").write_text("base")
        anchor=self.commit()
        p=patch.object(b,"ANCHOR",anchor)
        p.start()
        self.addCleanup(p.stop)
        self.rows={r:b.initial(r) for r in b.NEW}
        self.file=self.repo/b.PATH
        self.file.parent.mkdir()
        self.file.write_bytes(wire(self.rows))
        self.main=self.commit()
        self.clock=Clock()
        self.fake=Fake(self.clock)
        self.fake.main=self.main
        self.store=ctl.StateStore(Path(t.name)/"state")
        self.cli=ctl.Controller(ctl.Gateway(self.fake),self.store,clock=self.clock,output=lambda _:None)
        self.cli.ask=lambda _:"INITIALIZE"
        self.cli.run("initialize")

    def accept(self,phrase,action="control-accept"):
        it=iter([CORE,str(self.repo),phrase])
        self.cli.ask=lambda _:next(it)
        self.assertEqual(self.cli.run(action),"B1_GENERATION_RECORDED")

    def step(self,phase="dry-run",pr_no=100,extra=False):
        self.git("switch","-qc","control"+str(pr_no))
        self.rows=changed(self.rows,CORE,phase,pr_no)
        self.file.write_bytes(wire(self.rows))
        if extra:
            (self.repo/"ordinary").write_text("tampered")
        head=self.commit()
        self.git("switch","-q","main")
        self.git("merge","--no-ff","-m","merge",head)
        self.fake.main=self.git("rev-parse","HEAD")
        self.fake.prs[pr_no]=pr(pr_no,self.fake.main,head,START+timedelta(seconds=pr_no))

    def test_owner_accept_and_drain(self):
        self.accept("ACCEPT-G0")
        self.step()
        self.accept("ACCEPT")
        self.step("disabled",101)
        self.accept("STOP")
        with self.store.lock():
            self.assertFalse(b.floor(self.store,CORE)["drained"])
        self.fake.active.add("waiting")
        with self.assertRaises(ctl.Stop):
            self.accept("DRAINED","control-drained")
        self.fake.active.clear()
        self.accept("DRAINED","control-drained")
        with self.store.lock():
            self.assertTrue(b.floor(self.store,CORE)["drained"])
            with self.assertRaises(b.ControlError):
                b.rollback_check(self.store,False)
            b.rollback_check(self.store,True)

    def test_checkout_rejects_reappearing_row(self):
        self.accept("ACCEPT-G0")
        self.step()
        self.accept("ACCEPT")
        with self.store.lock():
            proof=b.floor(self.store,CORE)["proof"]
        from types import SimpleNamespace
        obj=SimpleNamespace(**proof, repository=CORE, control_pr=100, record_hash=b.digest(self.rows[CORE]))
        with patch.object(b,"CONTROL_PATH",self.file):
            b.GrantV2.verify_checkout(obj,self.fake.main)
            saved=self.file.read_bytes()
            self.step("disabled",101)
            self.file.write_bytes(saved)
            obj.main_sha=self.commit()
            with self.assertRaises(b.ControlError):
                b.GrantV2.verify_checkout(obj,obj.main_sha)

    def test_local_seal_rejects_floor_loss_and_rollback(self):
        self.accept("ACCEPT-G0")
        with self.store.lock():
            path=b.local_path(self.store, CORE)
            baseline=path.read_bytes()
            path.unlink()
        with self.assertRaises(ctl.Stop):
            self.accept("ACCEPT-G0")
        path.write_bytes(baseline)
        path.chmod(0o600)
        self.step()
        self.accept("ACCEPT")
        path.write_bytes(baseline)
        with self.store.lock(), self.assertRaises(b.ControlError):
            b.floor(self.store,CORE)

    def test_mixed_commit_rejected(self):
        self.accept("ACCEPT-G0")
        self.step(extra=True)
        with self.assertRaises(ctl.Stop):
            self.accept("ACCEPT")

    def test_no_late_init_rewind_or_reuse(self):
        self.step()
        with self.assertRaises(ctl.Stop):
            self.accept("ACCEPT-G0")
        self.step("disabled",101)
        self.accept("RECOVER-STOP","control-recover")
        with self.assertRaises(ctl.Stop):
            self.accept("DRAINED","control-drained")
        self.clock.now+=timedelta(minutes=11)
        self.accept("DRAINED","control-drained")
        self.fake.main=self.main
        with self.assertRaises(ctl.Stop):
            self.accept("ACCEPT-G0")

    def test_pending_blocks_expansion(self):
        self.accept("ACCEPT-G0")
        self.step()
        with self.store.lock():
            state=self.store.load()
            state["pending"]=dict(request_id=1,digest="f"*64,stage="reserved",
                                  approval_id=None,after_meta=None,expires_at=b.stamp(NOW))
            self.store.save(state)
        with self.assertRaises(ctl.Stop):
            self.accept("ACCEPT")
        self.step("disabled",101)
        self.accept("STOP")
        with self.assertRaises(ctl.Stop):
            self.accept("DRAINED","control-drained")
