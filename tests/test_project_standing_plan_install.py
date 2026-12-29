"""Execute the documented R13 owner heredoc in isolated synthetic HOME/repo."""
from dataclasses import replace
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

from tools import project_standing_plan as p
from test_project_standing_plan import FakeAPI, NOW, raw

ROOT = Path(__file__).resolve().parents[1]
FILES = (
    "tools/project_standing_plan.py", "tools/project-standing-plan-shortcut.ps1",
    "tools/project_config.json", "tools/project_api.py", "tools/project_update.py",
    "tools/project_diagnostics.py", "tools/project_request_ingress.py",
    "tools/project_request_worker.py", "tools/project_request_ledger.py",
    "tools/project_request_git.py", "tools/project_request_witness.py",
)
SCRIPT = (ROOT / "docs/project-standing-plan.md").read_text(encoding="utf-8").split(
    "bash <<'P13_INSTALL'\n", 1)[1].split("\nP13_INSTALL", 1)[0]


@unittest.skipUnless(os.name == "posix" and shutil.which("bash") and shutil.which("git")
                     and Path("/usr/bin/python3").exists(), "WSL/POSIX install fixture")
class R13Install(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.t = tempfile.TemporaryDirectory()
        cls.repo = Path(cls.t.name) / "repo"
        cls.repo.mkdir()
        cls.git("init", "-q")
        cls.git("config", "user.name", "Synthetic")
        cls.git("config", "user.email", "synthetic@example.invalid")
        for name in FILES:
            path = cls.repo / name
            path.parent.mkdir(exist_ok=True)
            shutil.copyfile(ROOT / name, path)
        cls.git("add", ".")
        cls.git("commit", "-qm", "old")
        cls.old = cls.git("rev-parse", "HEAD").strip()
        cls.oldtree = cls.git("rev-parse", "HEAD^{tree}").strip()
        with (cls.repo / FILES[0]).open("ab") as f:
            f.write(b"\n# synthetic version identity\n")
        cls.git("commit", "-qam", "new")
        cls.new = cls.git("rev-parse", "HEAD").strip()
        cls.newtree = cls.git("rev-parse", "HEAD^{tree}").strip()

    @classmethod
    def tearDownClass(cls):
        cls.t.cleanup()

    @classmethod
    def git(cls, *args):
        return subprocess.check_output(["git", *args], cwd=cls.repo, text=True)

    def setUp(self):
        self.home_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.home_tmp.cleanup)
        self.home = Path(self.home_tmp.name)
        self.dest = self.home / ".local/lib/dev-workflow-p13-plan"
        self.state = self.home / ".local/state/dev-workflow-p13-plan"
        self.backup = self.dest.with_name(self.dest.name + ".previous-" + self.old)
        self.env = dict(os.environ, HOME=str(self.home))

    def run_script(self, mode, *, old=None, new=None, inject=None):
        old = old or (self.old, self.oldtree)
        new = new or (self.new, self.newtree)
        script = SCRIPT
        for key, value in zip(("MODE", "REPO", "OLD_SHA", "OLD_TREE", "NEW_SHA", "NEW_TREE"),
                              (mode, str(self.repo), *old, *new)):
            script = re.sub(r"^" + key + r"=.*$", key + "=" + value, script, flags=re.M)
        if inject:
            script = inject(script)
        return subprocess.run(["bash"], input=script, cwd=self.home, env=self.env,
                              text=True, capture_output=True, timeout=30)

    def assert_ok(self, result):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def install_old(self, *, legacy=False):
        self.assert_ok(self.run_script("install", new=(self.old, self.oldtree)))
        self.verify(self.dest, self.old)
        if legacy:
            (self.dest / "REVIEWED_SHA").unlink()

    def verify(self, directory, sha, marker=True):
        self.assertEqual(set(x.name for x in directory.iterdir()),
                         {"tools", "REVIEWED_SHA"} if marker else {"tools"})
        self.assertEqual({x.name for x in (directory / "tools").iterdir()},
                         {Path(x).name for x in FILES})
        for name in FILES:
            self.assertEqual((directory / name).read_bytes(),
                             subprocess.check_output(["git", "show", sha + ":" + name],
                                                     cwd=self.repo))
            self.assertEqual((directory / name).stat().st_mode & 0o777, 0o600)
        if marker:
            self.assertEqual((directory / "REVIEWED_SHA").read_bytes(), (sha + "\n").encode())

    def snapshot(self):
        result = {}
        for f in sorted(self.state.iterdir()):
            result[f.name] = (f.read_bytes(), f.stat().st_ino, f.stat().st_mode)
        return result

    def test_initial_update_rollback_without_state_file_and_reexecution(self):
        self.install_old()
        self.assertFalse((self.state / "state.json").exists())
        before = self.snapshot()
        self.assert_ok(self.run_script("update"))
        self.verify(self.dest, self.new)
        self.verify(self.backup, self.old)
        self.assertEqual(self.snapshot(), before)
        self.assert_ok(self.run_script("update", old=(self.new, self.newtree)))
        self.assert_ok(self.run_script("rollback", old=(self.new, self.newtree),
                                       new=(self.old, self.oldtree)))
        self.verify(self.dest, self.old)
        self.verify(self.backup, self.old)
        self.assertEqual(self.snapshot(), before)
        result = subprocess.run(["/usr/bin/python3", "-E", "-s", "-B",
                                 str(self.dest / FILES[0]), "menu"],
                                input="0\n", text=True, capture_output=True, env=self.env)
        self.assert_ok(result)

    def test_legacy_with_state_and_rollback(self):
        self.install_old(legacy=True)
        # The old and new parser share schema v1; save a real known/applied
        # record plus a draft through existing public-independent fixture API.
        with p.LocalStore(self.state) as store:
            planner = p.Planner(store.load(), FakeAPI(), now=lambda: NOW)
            planner.import_policy(raw(), owner_applied=True)
            store.save(replace(planner.state, draft=planner.proposal))
        before = self.snapshot()
        self.assert_ok(self.run_script("update"))
        self.verify(self.dest, self.new)
        self.verify(self.backup, self.old, marker=False)
        self.assertEqual(self.snapshot(), before)
        self.assert_ok(self.run_script("rollback", old=(self.new, self.newtree),
                                       new=(self.old, self.oldtree)))
        self.verify(self.dest, self.old)
        self.assertEqual(self.snapshot(), before)

    def test_corrupt_marker_unknown_file_modified_file_permissions_links(self):
        self.install_old()
        marker = self.dest / "REVIEWED_SHA"
        good = marker.read_bytes()
        def reject():
            result = self.run_script("update")
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertFalse(self.backup.exists())
        for value in (b"short", (self.new + "\n").encode(), good + b"\n", good[:-1]):
            marker.write_bytes(value)
            reject()
        marker.write_bytes(good)
        marker.chmod(0o644)
        reject()
        marker.chmod(0o600)
        extra = self.dest / "unexpected"
        extra.touch()
        reject()
        extra.unlink()
        f = self.dest / FILES[0]
        original = f.read_bytes()
        f.write_bytes(original + b"# edit")
        reject()
        f.write_bytes(original)
        f.chmod(0o644)
        reject()
        f.chmod(0o600)
        os.link(f, extra)
        reject()
        extra.unlink()
        marker.unlink()
        outside = self.home / "marker"
        outside.write_bytes(good)
        marker.symlink_to(outside)
        reject()
        marker.unlink()
        marker.write_bytes(good)
        marker.chmod(0o600)
        self.verify(self.dest, self.old)

    def test_lock_and_invalid_state(self):
        self.install_old()
        with p.LocalStore(self.state):
            self.assertNotEqual(self.run_script("update").returncode, 0)
        self.assertFalse(self.backup.exists())
        bad = self.state / "state.json"
        bad.write_bytes(b"not json")
        bad.chmod(0o600)
        before = self.snapshot()
        self.assertNotEqual(self.run_script("update").returncode, 0)
        self.verify(self.dest, self.old)
        self.assertEqual(self.snapshot(), before)

    def test_injected_second_rename_failure_restores_old(self):
        self.install_old()
        before = self.snapshot()
        def inject(script):
            return script.replace("                os.rename(stage, dest)",
                                  '                raise OSError("synthetic rename failure")')
        self.assertNotEqual(self.run_script("update", inject=inject).returncode, 0)
        self.verify(self.dest, self.old)
        self.assertFalse(self.backup.exists())
        self.assertEqual(self.snapshot(), before)
        stages = list(self.dest.parent.glob(".p13-stage.*"))
        self.assertEqual(len(stages), 1)
        self.verify(stages[0], self.new)

    def test_old_sha_marker_mismatch_and_backup_collision(self):
        self.install_old()
        self.assertNotEqual(self.run_script("update", old=(self.new, self.newtree)).returncode, 0)
        self.backup.mkdir(mode=0o700)
        self.assertNotEqual(self.run_script("update").returncode, 0)
        self.verify(self.dest, self.old)

    def test_owner_lock_unsafe_and_missing(self):
        self.install_old()
        lock = self.state / "owner.lock"
        lock.chmod(0o644)
        self.assertNotEqual(self.run_script("update").returncode, 0)
        lock.chmod(0o600)
        extra = self.home / "hardlinked-lock"
        os.link(lock, extra)
        self.assertNotEqual(self.run_script("update").returncode, 0)
        extra.unlink()
        lock.unlink()
        self.assertNotEqual(self.run_script("update").returncode, 0)
        self.assertFalse(lock.exists())
        self.verify(self.dest, self.old)

    def test_interruption_then_recover_preserves_old_backup_and_state(self):
        self.install_old()
        before = self.snapshot()
        # Synthetic equivalent of power loss after old dir rename.
        self.dest.rename(self.backup)
        self.assertNotEqual(self.run_script("update").returncode, 0)
        self.assertFalse(self.dest.exists())
        self.assert_ok(self.run_script("recover", new=(self.old, self.oldtree)))
        self.verify(self.dest, self.old)
        self.verify(self.backup, self.old)
        self.assertEqual(self.snapshot(), before)

    def test_conditional_shell_failure_never_runs_status(self):
        self.install_old()
        # The explicitly guarded Python command must stop even when the
        # pasted shell is invoked under an AND/OR conditional.
        script = SCRIPT.replace('MODE=update', 'MODE=update').replace(
            'REPO="$HOME/path/to/reviewed/dev-workflow"', f'REPO="{self.repo}"')
        result = subprocess.run(["bash"], input="if bash <<'TEST'\n" + script +
                                "\nTEST\nthen exit 0; else exit 42; fi\n",
                                cwd=self.home, env=self.env, text=True, capture_output=True)
        self.assertEqual(result.returncode, 42, result.stdout + result.stderr)
        self.assertNotIn("P13 VERIFIED_SHA", result.stdout)
        self.assertNotIn("usage:", result.stdout)
        self.verify(self.dest, self.old)

    def test_missing_distribution_file_and_directory_symlink(self):
        self.install_old()
        f = self.dest / FILES[0]
        f.unlink()
        self.assertNotEqual(self.run_script("update").returncode, 0)
        f.write_bytes(subprocess.check_output(["git", "show", self.old + ":" + FILES[0]],
                                              cwd=self.repo))
        f.chmod(0o600)
        moved = self.dest.with_name("moved")
        self.dest.rename(moved)
        self.dest.symlink_to(moved, target_is_directory=True)
        self.assertNotEqual(self.run_script("update").returncode, 0)
        self.verify(moved, self.old)
