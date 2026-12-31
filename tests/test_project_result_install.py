"""Review-pinned independent deployment through the documented upgrade block.

Only synthetic HOME, public Git objects already present in the checkout,
local PTY, and fake API/reader are used.
"""
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile
import unittest

from test_project_result import binding
from test_projectctl import NOW, INTAKE, IID, META, request
from tools import projectctl as ctl

ROOT=Path(__file__).resolve().parents[1]
OLD53="5c5048094c519d2feb0a32e2f54439a81c88ff95"
OLD55="e92ba63923efa628b380f300fef355894fbeb811"
OLD56="fb57f28edc5b3712b60d44198ad47739aba9ddc4"
OLD78="24bbc2ed714e134da30e0b012e4f614dca4b8625"
OLD59="40b41a5e52f2c84ab9b6427dbfebc3c997ca0269"
CORE=("tools/projectctl.py","tools/project_request_ingress.py","tools/project_update.py",
      "tools/project_api.py","tools/project_diagnostics.py","tools/project_config.json")
P12=("tools/projectctl_diagnostics.py","tools/projectctl-shortcut.ps1")
P10=("tools/project_result_client.py","tools/project_result_reader.py",
     "tools/project_request_ledger.py","tools/project_request_witness.py","tools/project_request_git.py")


def git(*args):
    return subprocess.check_output(["git",*args],cwd=ROOT)


def run_pty(args,env,*,input_text=b""):
    import pty
    import select
    import time
    master,slave=pty.openpty()
    p=subprocess.Popen(args,cwd=ROOT,env=env,stdin=slave,stdout=slave,stderr=slave)
    os.close(slave)
    out=b""
    try:
        if input_text:os.write(master,input_text)
        deadline=time.monotonic()+15
        while time.monotonic()<deadline:
            if select.select([master],[],[],.1)[0]:
                try:out+=os.read(master,4096)
                except OSError:break
            if p.poll() is not None and not select.select([master],[],[],0)[0]:break
        return p.wait(timeout=2),out.decode("utf-8",errors="replace")
    finally:
        if p.poll() is None:p.kill();p.wait()
        os.close(master)


@unittest.skipUnless(sys.platform.startswith("linux"),"Linux WSL-style install/PTY/flock")
class IndependentInstall(unittest.TestCase):
    def setup_case(self,home,old):
        dest=home/".local/lib/dev-workflow-p12";dest.mkdir(parents=True,mode=0o700)
        state=home/".local/state/dev-workflow-p12";state.mkdir(parents=True,mode=0o700)
        gh=home/".config/dev-workflow-p12-gh";gh.mkdir(parents=True,mode=0o700)
        marker=gh/"synthetic-auth-marker";marker.write_text("synthetic only")
        marker.chmod(0o600)
        files=CORE+tuple(f for f in P12 if (old in (OLD55,OLD56,OLD59,OLD78) or f.endswith(".ps1")))
        if old in (OLD56,OLD59,OLD78): files+=P10
        with tarfile.open(fileobj=io.BytesIO(git("archive",old,*files))) as t:
            t.extractall(dest,filter="data")
        for p in dest.rglob("*"):
            p.chmod(0o700 if p.is_dir() else 0o600)
        if old in (OLD55,OLD56,OLD59,OLD78):
            sha=dest/"REVIEWED_SHA";sha.write_text(old+"\n");sha.chmod(0o600)
        store=ctl.StateStore(state)
        journal=dict(version=1,intake=[INTAKE,IID],baseline=META,attempted=[],pending=None)
        with store.lock():store.save(journal)
        return dest,state,marker,store,journal

    def test_old_status_during_v2_pending_cannot_issue_a_second_grant(self):
        with tempfile.TemporaryDirectory() as tmp:
            home=Path(tmp)
            dest,state,marker,store,journal=self.setup_case(home,OLD78)
            pending=dict(request_id=101,digest=binding()["digest"],stage="posted",
                         approval_id=222,after_meta=META,expires_at=ctl.stamp(NOW))
            with store.lock():
                store.save({**journal,"pending":pending})
                ctl.b1.mark_v2(store)
            old=store.path.read_bytes()
            env=dict(HOME=str(home),PATH="/usr/bin:/bin",LC_ALL="C.UTF-8")
            for action in ("status","approve"):
                rc,out=run_pty(["/usr/bin/python3","-E","-s","-B",str(dest/CORE[0]),action],env)
                self.assertIn("PENDING",out)
                if action=="approve":
                    self.assertNotEqual(rc,0)
                self.assertEqual(store.path.read_bytes(),old)

    def test_documented_upgrade_from_both_and_rollback_fail_closed(self):
        script=(ROOT/"docs/projectctl-owner-result.md").read_text(encoding="utf-8").split("~~~bash\n",1)[1].split("~~~",1)[0]
        new=git("rev-parse","HEAD").decode().strip()
        # The CI's synthetic merge commit or reviewed local commit contains all files.
        for f in CORE+P12+P10+("tools/project_individual_control.py",):
            git("cat-file","-e",f"{new}:{f}")
        for old in (OLD53,OLD55,OLD56,OLD59,OLD78):
            with self.subTest(old=old),tempfile.TemporaryDirectory() as tmp:
                home=Path(tmp)
                dest,state,marker,store,journal=self.setup_case(home,old)
                env=dict(HOME=str(home),PATH="/usr/bin:/bin",LC_ALL="C.UTF-8",OLD_SHA=old,NEW_SHA=new)
                # P10 configuration, independent floor and encrypted credential
                # placeholders are owner data outside the install directory.
                read_cfg=home/".config/dev-workflow-p10"
                read_cfg.mkdir(mode=0o700)
                markers=[]
                for name in ("reader.json","floor.json","ledger.dpapi","witness.dpapi","project.dpapi"):
                    path=read_cfg/name
                    path.write_bytes(("synthetic-"+name).encode())
                    path.chmod(0o600)
                    markers.append((path,path.read_bytes()))
                snapshot=(store.path.read_bytes(),store.lock_path.stat().st_ino,marker.read_bytes())
                def upgrade(a,b):
                    return run_pty(["bash","-c",script],{**env,"OLD_SHA":a,"NEW_SHA":b})
                def preserved():
                    self.assertEqual(snapshot,(store.path.read_bytes(),store.lock_path.stat().st_ino,marker.read_bytes()))
                    for path,data in markers: self.assertEqual(path.read_bytes(),data)
                rc,out=upgrade(old,new)
                self.assertEqual(rc,0,out)
                self.assertIn("READY",out)
                preserved()
                for f in CORE+P12+P10+("tools/project_individual_control.py",):
                    self.assertEqual((dest/f).read_bytes(),git("show",f"{new}:{f}"))
                self.assertIn("--hold-on-exit",(dest/P12[1]).read_text(encoding="utf-8"))
                rc,out=run_pty(["/usr/bin/python3","-E","-s","-B",str(dest/CORE[0]),"--help"],env)
                self.assertEqual(rc,0,out);self.assertIn("result,wait",out);self.assertIn("--hold-on-exit",out)
                # Failing attempts must not replace install, journal or auth.
                with store.lock():
                    rc,_=upgrade(new,old)
                    self.assertNotEqual(rc,0)
                preserved()
                if old==OLD59:
                    extra=dest/"tools/unknown.py"
                    extra.write_bytes(b"")
                    self.assertNotEqual(upgrade(new,old)[0],0)
                    extra.unlink()
                    unsafe=dest/CORE[1]
                    unsafe.chmod(0o666)
                    self.assertNotEqual(upgrade(new,old)[0],0)
                    unsafe.chmod(0o600)
                    self.assertEqual((dest/"REVIEWED_SHA").read_text().strip(),new)
                    preserved()
                dirty=dest/CORE[0];original=dirty.read_bytes()
                dirty.write_bytes(original+b"\n# synthetic dirty\n")
                rc,_=upgrade(new,old)
                self.assertNotEqual(rc,0)
                self.assertTrue(dirty.read_bytes().endswith(b"synthetic dirty\n"))
                dirty.write_bytes(original)
                p=dict(request_id=101,digest=binding()["digest"],stage="posted",
                    approval_id=222,after_meta=META,expires_at=ctl.stamp(NOW))
                with store.lock():store.save({**journal,"pending":p})
                pending_bytes=store.path.read_bytes()
                rc,out=upgrade(new,old)
                self.assertNotEqual(rc,0);self.assertIn("pending exists",out)
                self.assertEqual(store.path.read_bytes(),pending_bytes)
                self.assertEqual((dest/"REVIEWED_SHA").read_text().strip(),new)
                # Exercise the actual installed entrypoint and parser with a
                # no-network synthetic Gateway and typed reader (no PAT).
                fake_script=r"""
import sys
sys.path.insert(0,sys.argv[1])
import projectctl as c
import project_result_client as cl
import project_result_reader as rd
from unittest.mock import patch
from types import SimpleNamespace
from pathlib import Path
reader=SimpleNamespace(inquire=lambda *a,**k:(rd.result(),"unavailable",None,"not_observed","not_observed","unavailable","unavailable"))
original=Path.is_file
def fixed(self):
    if str(self) in ("/usr/bin/gh","/usr/local/bin/gh"):return True
    return original(self)
with patch.object(Path,"is_file",fixed),patch.object(c.os,"access",return_value=True),patch.object(c,"Gh",return_value=object()),patch.object(c,"Gateway",return_value=object()),patch.object(cl.ResultClient,"configured",return_value=reader):
    raise SystemExit(c.main(sys.argv[2:]))
"""
                for action in (("status",),("result",),("wait",),("--hold-on-exit","menu")):
                    rc,out=run_pty(["/usr/bin/python3","-E","-s","-B","-c",fake_script,str(dest/"tools"),*action],env,input_text=b"\n\n")
                    self.assertEqual(rc,0,(action,out))
                    self.assertIn("PENDING",out)
                    if "--hold-on-exit" in action:self.assertIn("Enter",out)
                    self.assertEqual(store.path.read_bytes(),pending_bytes)
                # Synthetic owner resolution to READY; rollback only retains
                # current journal, not an old copy.
                with store.lock():store.save(journal)
                snapshot=(store.path.read_bytes(),store.lock_path.stat().st_ino,marker.read_bytes())
                rc,out=upgrade(new,old)
                self.assertEqual(rc,0,out);self.assertIn("READY",out)
                preserved()
                self.assertEqual((dest/CORE[0]).read_bytes(),git("show",f"{old}:{CORE[0]}"))

    def check_layout(self, old, mutate, accepted=False):
        script = (ROOT/"docs/projectctl-owner-result.md").read_text(encoding="utf-8").split(
            "~~~bash\n", 1)[1].split("~~~", 1)[0]
        new = git("rev-parse", "HEAD").decode().strip()
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            dest, state, auth, store, _ = self.setup_case(home, old)
            mutate(dest)
            def snapshot():
                return [(p.relative_to(dest), p.lstat().st_ino, p.lstat().st_mode,
                         p.read_bytes() if p.is_file() else None)
                        for p in sorted(dest.rglob("*"))]
            before = snapshot()
            inode = dest.stat().st_ino
            evidence = store.path.read_bytes(), store.lock_path.stat().st_ino, auth.read_bytes()
            rc, out = run_pty(["bash", "-c", script], dict(
                HOME=tmp, PATH="/usr/bin:/bin", LC_ALL="C.UTF-8", OLD_SHA=old, NEW_SHA=new))
            self.assertEqual(evidence, (store.path.read_bytes(), store.lock_path.stat().st_ino,
                                        auth.read_bytes()))
            if accepted:
                self.assertEqual(rc, 0, out)
                self.assertIn("READY", out)
                self.assertEqual((dest/"REVIEWED_SHA").read_bytes(), (new+"\n").encode())
            else:
                self.assertNotEqual(rc, 0, out)
                self.assertNotIn("READY", out)
                self.assertEqual(dest.stat().st_ino, inode)
                self.assertEqual(snapshot(), before)
                self.assertFalse(list(dest.parent.glob(".p12-backup.*")))

    def test_r8_required_distribution_members(self):
        for old in (OLD53, OLD55, OLD56, OLD59):
            with self.subTest(old=old, missing=True):
                missing = CORE[0] if old == OLD53 else P12[1]
                self.check_layout(old, lambda d: (d/missing).unlink())
            with self.subTest(old=old, modified=True):
                self.check_layout(old, lambda d: (d/P12[1]).write_bytes(b"modified"))
        for old in (OLD56, OLD59):
            self.check_layout(old, lambda d: (d/P10[0]).unlink())

    def test_r8_legacy_initial_installs(self):
        self.check_layout(OLD53, lambda d: (d/P12[1]).unlink(), accepted=True)
        self.check_layout(OLD55, lambda d: (d/"REVIEWED_SHA").unlink(), accepted=True)

    def test_r9_byte_exact_and_link_safety(self):
        for old in (OLD53, OLD55, OLD56, OLD59):
            for case in (BAD_MARKERS if old == OLD59 else ("double",)):
                with self.subTest(old=old, case=case):
                    self.check_layout(old, lambda d: damage_marker(d/"REVIEWED_SHA", old, case))
        self.check_layout(OLD56, lambda d: (d/"REVIEWED_SHA").unlink())


BAD_MARKERS = ("no-lf", "double", "many", "crlf", "leading", "trailing", "wrong",
               "empty", "missing", "symlink", "hardlink", "permissions")


def damage_marker(path, sha, case):
    valid = sha + "\n"
    values = {"no-lf": sha, "double": valid+"\n", "many": valid+"\n\n",
              "crlf": sha+"\r\n", "leading": " "+valid, "trailing": sha+" \n",
              "wrong": "a"*40+"\n", "empty": ""}
    path.write_bytes(values.get(case, valid).encode("ascii"))
    path.chmod(0o600)
    other = path.parent.parent/"other"
    if case == "missing":
        path.unlink()
    elif case == "symlink":
        path.rename(other)
        path.symlink_to(other)
    elif case == "hardlink":
        other.hardlink_to(path)
    elif case == "permissions":
        path.chmod(0o644)


if __name__=="__main__":
    unittest.main()
