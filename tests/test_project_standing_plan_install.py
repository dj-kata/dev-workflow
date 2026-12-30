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
REVIEWED_P13 = "43e401b8df10cf351e83e697158e74fe86ad0ff2"
REVIEWED_P17 = "423e6ed7d40aa8fab0d0567b8ef0947b309ab77c"
MERGED_BASE = "c72eb61ee51433dfaeebf51cfba9e3b5c28d0c8f"
REVIEWED_PR72 = "55e9abf819f0363f90a8385136842778607b35f3"
FILES = (
    "tools/project_standing_plan.py", "tools/project-standing-plan-shortcut.ps1",
    "tools/project_config.json", "tools/project_api.py", "tools/project_update.py",
    "tools/project_diagnostics.py", "tools/project_request_ingress.py",
    "tools/project_request_worker.py", "tools/project_request_ledger.py",
    "tools/project_request_git.py", "tools/project_request_witness.py",
)
OPTIONAL_FILES = ("tools/project_standing_remote.py", "tools/project_standing_candidates.py")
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
        for name in FILES + OPTIONAL_FILES:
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
        present = set(subprocess.check_output(
            ["git", "ls-tree", "--name-only", sha, "--", *OPTIONAL_FILES], cwd=self.repo,
            text=True).splitlines())
        expected = FILES + tuple(name for name in OPTIONAL_FILES if name in present)
        self.assertEqual({x.name for x in (directory / "tools").iterdir()},
                         {Path(x).name for x in expected})
        for name in expected:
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

    def _git_version(self, sha):
        def git(*args):
            return subprocess.check_output(["git", *args], cwd=ROOT, text=True).strip()
        self.assertEqual(git("rev-parse", "--verify", sha + "^{commit}"), sha)
        return sha, git("rev-parse", sha + "^{tree}")

    def _independent_runtime(self):
        # Preserve original P13 shortcut flags; test P17's documented isolated
        # invocation alongside P13 at the historical (different) version.
        hostile = self.home / "hostile"
        env = dict(self.env, PYTHONPATH=str(hostile), PYTHONUSERBASE=str(hostile))
        for cmd, args, input_text in (
                (["-E", "-s", "-B", str(self.dest / FILES[0])], ["status"], None),
                (["-E", "-s", "-B", str(self.dest / FILES[0])],
                 ["--hold-on-exit", "menu"], "0\n"),
                (["-I", "-B", str(self.p17)], ["--days", "7", "--help"], None)):
            result = subprocess.run(
                ["/usr/bin/python3", *cmd, *args], cwd=hostile,
                env=env, text=True, input=input_text, capture_output=True, timeout=10)
            self.assert_ok(result)
        self.assertEqual(self.p17.read_bytes(), self.p17_bytes)
        self.assertEqual(self.p17.stat().st_ino, self.p17_inode)
        self.assertEqual((self.p17.parent.parent / "REVIEWED_SHA").read_bytes(),
                         (REVIEWED_P17 + "\n").encode())

    def _reviewed_r4_transition(self, sha):
        self.repo = ROOT
        self.old, self.oldtree = self._git_version(sha)
        self.new, self.newtree = self._git_version(
            subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT,
                                    text=True).strip())
        if self.old == self.new:
            self.skipTest("R4 upgrade requires a newer committed HEAD")
        self.backup = self.dest.with_name(self.dest.name + ".previous-" + self.old)
        hostile = self.home / "hostile"
        hostile.mkdir()
        # Both cwd (standalone invocation) and environment search path must
        # be ignored. P13 installer uses stdin, where -I protects cwd imports.
        for directory in (hostile, self.home):
            for module in ("json", "pathlib", "project_api", "project_api_budget",
                           "project_public_budget", "project_public_budget_core", "api_budget",
                           "project_standing_candidates"):
                (directory / (module + ".py")).write_text(
                    'raise RuntimeError("unexpected external import")', encoding="utf-8")
        self.env.update(PYTHONPATH=str(hostile), PYTHONUSERBASE=str(hostile))
        self.p17 = self.home / ".local/lib/dev-workflow-p17/tools/project_schedule_status.py"
        self.p17.parent.mkdir(parents=True, mode=0o700)
        self.p17_bytes = subprocess.check_output(
            ["git", "show", REVIEWED_P17 + ":tools/project_schedule_status.py"], cwd=ROOT)
        self.p17.write_bytes(self.p17_bytes)
        self.p17.chmod(0o600)
        self.p17.parent.parent.chmod(0o700)
        marker = self.p17.parent.parent / "REVIEWED_SHA"
        marker.write_bytes((REVIEWED_P17 + "\n").encode())
        marker.chmod(0o600)
        self.p17_inode = self.p17.stat().st_ino
        self.install_old()
        with p.LocalStore(self.state) as store:
            planner = p.Planner(store.load(), FakeAPI(), now=lambda: NOW)
            planner.import_policy(raw(), owner_applied=True)
            store.save(replace(planner.state, draft=planner.proposal))
        before = self.snapshot()
        self._independent_runtime()
        self.assertEqual(self.snapshot(), before)
        self.assert_ok(self.run_script("update"))
        self.verify(self.dest, self.new)
        self.verify(self.backup, self.old)
        self._independent_runtime()
        self.assertEqual(self.snapshot(), before)
        self.assert_ok(self.run_script("rollback", old=(self.new, self.newtree),
                                       new=(self.old, self.oldtree)))
        self.verify(self.dest, self.old)
        self.verify(self.backup, self.old)
        self._independent_runtime()
        self.assertEqual(self.snapshot(), before)

    def test_r4_reviewed_pr68_to_head_and_rollback_mixed_versions(self):
        self.assertEqual(self._git_version(REVIEWED_P13)[1],
                         "0530d3f10ade4f7bf5e18aade5c862b8e32a6750")
        self._reviewed_r4_transition(REVIEWED_P13)

    def test_r4_merged_main_to_head_and_rollback_mixed_versions(self):
        self.assertEqual(self._git_version(MERGED_BASE)[1],
                         "723a30e17d85278de5d5b2dad4a18b5163b6ac1c")
        self._reviewed_r4_transition(MERGED_BASE)

    def test_r7_reviewed_pr72_to_head_and_rollback_mixed_versions(self):
        self.assertEqual(self._git_version(REVIEWED_PR72)[1],
                         "2c5358b82eab342e4dbb1c4e41aa853b17e1341e")
        self._reviewed_r4_transition(REVIEWED_PR72)

    def test_r89_owner_88d70c0_to_head_and_rollback_mixed_versions(self):
        sha = "88d70c09cefd4177f94665674121d526d2ef9e12"
        self.assertEqual(self._git_version(sha)[1], "b4308cc51cb11e163c5e5e5dd29061597288b8d4")
        self._reviewed_r4_transition(sha)

    def test_step18_owner_3a1d7de_to_integrated_head_and_rollback(self):
        sha = "3a1d7ded0de43efc0276a0382d9fcddd359ad1c0"
        self.assertEqual(self._git_version(sha)[1], "000ee86b752ac861b40a51fc4f2eaaa469cd7d45")
        self._reviewed_r4_transition(sha)

    def test_step18_a1b1_only_to_integrated_head_and_rollback(self):
        sha = "f41fc14fa82dd3d35f9f9b536c4538dd5898fe02"
        self.assertEqual(self._git_version(sha)[1], "f519321129bdf0fa2295700476c6510e42e30288")
        self._reviewed_r4_transition(sha)

    def test_step18_p21_only_to_integrated_head_and_rollback(self):
        sha = "f0997462695514d872ae9ab495ea486f74c77e84"
        self.assertEqual(self._git_version(sha)[1], "d1855c83c3e97ffdf7e60e75667c92a1ec82d7e9")
        self._reviewed_r4_transition(sha)

    def test_a1b1_module_tamper_and_missing_refuse(self):
        self.install_old()
        f = self.dest / "tools/project_standing_remote.py"
        old = f.read_bytes()
        f.write_bytes(old + b"# tamper")
        self.assertNotEqual(self.run_script("update").returncode, 0)
        self.assertFalse(self.backup.exists())
        f.unlink()
        self.assertNotEqual(self.run_script("update").returncode, 0)
        self.assertFalse(self.backup.exists())
        f.write_bytes(old)
        f.chmod(0o600)
        self.assert_ok(self.run_script("update"))

    def test_a1b1_future_journal_blocks_install_changes(self):
        self.install_old()
        hold = self.state / "a1b-transaction.json"
        hold.write_text("{}", encoding="utf-8")
        hold.chmod(0o600)
        before = self.snapshot()
        result = self.run_script("update")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("A1B_JOURNAL_HOLD", result.stderr)
        self.verify(self.dest, self.old)
        self.assertEqual(self.snapshot(), before)

    def test_p21_new_module_missing_or_modified_stops_update(self):
        self.install_old()
        module = self.dest / "tools/project_standing_candidates.py"
        good = module.read_bytes()
        module.unlink()
        self.assertNotEqual(self.run_script("update").returncode, 0)
        self.assertFalse(self.backup.exists())
        module.write_bytes(good + b"# changed")
        module.chmod(0o600)
        self.assertNotEqual(self.run_script("update").returncode, 0)
        self.assertFalse(self.backup.exists())
        module.write_bytes(good)
        self.assert_ok(self.run_script("update"))
        self.verify(self.dest, self.new)
