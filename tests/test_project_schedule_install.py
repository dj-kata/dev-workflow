"""Execute the documented P17 setup/update/rollback in synthetic WSL HOME.

No API, real HOME, credentials, or Windows shortcut changes are involved.
Failure injection modifies the extracted test copy of the guide, not the CLI.
"""
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
OLD = "b08c5f4d5af749d170cf10b5f5292b52d511abad"
REVIEWED_P17 = "423e6ed7d40aa8fab0d0567b8ef0947b309ab77c"
MERGED_BASE = "c72eb61ee51433dfaeebf51cfba9e3b5c28d0c8f"
REVIEWED_PR72 = "55e9abf819f0363f90a8385136842778607b35f3"
REL = "tools/project_schedule_status.py"


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT)


def tree(sha):
    return git("rev-parse", sha + "^{tree}").decode().strip()


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux WSL-style fixed-path installation")
class ScheduleInstall(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.new = git("rev-parse", "HEAD").decode().strip()
        cls.new_data = git("show", cls.new + ":" + REL)
        cls.old_data = git("show", OLD + ":" + REL)
        cls.script = (ROOT / "docs/project-schedule-status.md").read_text(encoding="utf-8").split(
            "```bash\n", 1
        )[1].split("```", 1)[0]

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.parent = self.home / ".local/lib"
        self.dest = self.parent / "dev-workflow-p17"
        self.marker = self.dest / "REVIEWED_SHA"
        self.runtime = self.dest / REL
        # State and other tool placement are out of scope.
        self.sentinel = self.parent / "dev-workflow-p12" / "sentinel"
        self.sentinel.parent.mkdir(parents=True, mode=0o700)
        self.sentinel.write_bytes(b"synthetic only")
        self.inode = self.sentinel.stat().st_ino

    def tearDown(self):
        self.assertEqual(self.sentinel.read_bytes(), b"synthetic only")
        self.assertEqual(self.sentinel.stat().st_ino, self.inode)

    def install_old(self, marker=True, legacy=False, sha=OLD):
        self.runtime.parent.mkdir(parents=True, mode=0o700)
        self.runtime.write_bytes(git("show", sha + ":" + REL))
        self.runtime.chmod(0o644 if legacy else 0o600)
        self.dest.chmod(0o755 if legacy else 0o700)
        if marker:
            self.marker.write_bytes((sha + "\n").encode())
            self.marker.chmod(0o600)

    def run_guide(self, mode="update", old=OLD, new=None, backup="", new_tree=None,
                  legacy_backup="", inject=None):
        new = new or self.new
        values = {
            "repo": str(ROOT), "mode": mode, "old_sha": old,
            "old_tree": tree(old) if old else "", "new_sha": new,
            "new_tree": tree(new) if new_tree is None else new_tree, "backup": backup,
            "legacy_backup": legacy_backup,
        }
        import re
        script = self.script
        for key, value in values.items():
            script, count = re.subn(r"^" + key + r"=.*$", lambda _: key + "=" + shlex.quote(value),
                                    script, flags=re.M)
            self.assertEqual(count, 1, key)
        if inject:
            before, after = inject
            self.assertEqual(script.count(before), 1)
            script = script.replace(before, after)
        result = subprocess.run(["bash"], input=script, text=True,
                                env={"HOME": str(self.home), "PATH": "/usr/bin:/bin",
                                     "LC_ALL": "C.UTF-8"},
                                capture_output=True, timeout=20)
        return result

    def require_success(self, result):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def require_refused(self, result):
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("installed SHA:", result.stdout)

    def verify(self, sha, root=None):
        root = root or self.dest
        self.assertEqual({p.name for p in root.iterdir()}, {"tools", "REVIEWED_SHA"})
        self.assertEqual({p.name for p in (root / "tools").iterdir()},
                         {"project_schedule_status.py"})
        self.assertEqual((root / "REVIEWED_SHA").read_bytes(), (sha + "\n").encode())
        self.assertEqual((root / REL).read_bytes(), git("show", sha + ":" + REL))
        for p in [root, root / "tools"]:
            self.assertEqual(p.stat().st_mode & 0o777, 0o700)
        for p in [root / "REVIEWED_SHA", root / REL]:
            self.assertEqual(p.stat().st_mode & 0o777, 0o600)
            self.assertEqual(p.stat().st_nlink, 1)

    def backups(self):
        return sorted(self.parent.glob(".dev-workflow-p17-before.*/previous"))

    def test_r11_marker_update_rollback_and_repeat(self):
        self.install_old()
        self.require_success(self.run_guide())
        self.verify(self.new)
        backup, = self.backups()
        self.verify(OLD, backup)
        inode = self.dest.stat().st_ino
        self.require_success(self.run_guide())
        self.assertEqual(self.dest.stat().st_ino, inode)
        self.assertEqual(self.backups(), [backup])
        self.require_success(self.run_guide(old=self.new, new=OLD))
        self.verify(OLD)
        self.assertEqual(len(self.backups()), 2)
        self.verify(OLD, backup)

    def test_r11_legacy_without_marker(self):
        self.install_old(marker=False, legacy=True)
        self.require_success(self.run_guide())
        self.verify(self.new)
        saved, = self.backups()
        self.assertFalse((saved / "REVIEWED_SHA").exists())
        self.assertEqual((saved / REL).read_bytes(), self.old_data)
        self.require_success(self.run_guide(old=self.new, new=OLD))
        self.verify(OLD)

    def test_r11_initial_install_fixed_path_help(self):
        self.require_success(self.run_guide(mode="install", old=""))
        self.verify(self.new)
        self.assertFalse(self.backups())
        for args in ([], ["--days", "7"]):
            p = subprocess.run(["/usr/bin/python3", str(self.runtime), *args, "--help"],
                               capture_output=True, timeout=5)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn(b"--days", p.stdout)
        self.require_success(self.run_guide(mode="install", old=""))

    def test_r11_bad_marker_refused(self):
        self.install_old()
        for invalid in (b"", OLD.encode(), (OLD + "\n\n").encode(),
                        (self.new + "\n").encode(), b"main\n", b"0" * 40 + b"\n"):
            with self.subTest(invalid=invalid):
                self.marker.write_bytes(invalid)
                self.require_refused(self.run_guide())
                self.assertEqual(self.marker.read_bytes(), invalid)
                self.assertEqual(self.runtime.read_bytes(), self.old_data)
                self.assertFalse(self.backups())

    def test_r11_modified_file_unknown_file_and_wrong_tree(self):
        self.install_old()
        self.runtime.write_bytes(self.old_data + b"\n# local edit\n")
        self.require_refused(self.run_guide())
        self.runtime.write_bytes(self.old_data)
        extra = self.runtime.parent / ".p17-before.test"
        extra.write_bytes(b"legacy unknown backup")
        self.require_refused(self.run_guide())
        self.assertEqual(extra.read_bytes(), b"legacy unknown backup")
        extra.unlink()
        self.require_refused(self.run_guide(new_tree="0" * 40))
        self.verify(OLD)

    def test_r11_permissions_and_links(self):
        self.install_old()
        for path, mode in ((self.dest, 0o777), (self.runtime.parent, 0o770),
                           (self.runtime, 0o666), (self.marker, 0o644)):
            with self.subTest(path=path, mode=mode):
                path.chmod(mode)
                self.require_refused(self.run_guide())
                path.chmod(0o700 if path.is_dir() else 0o600)
        for path in (self.marker, self.runtime):
            with self.subTest(path=path):
                content = path.read_bytes()
                outside = self.home / "outside"
                outside.write_bytes(content)
                outside.chmod(0o600)
                path.unlink()
                path.symlink_to(outside)
                self.require_refused(self.run_guide())
                self.assertTrue(path.is_symlink())
                path.unlink()
                os.link(outside, path)
                self.require_refused(self.run_guide())
                self.assertEqual(path.stat().st_nlink, 2)
                path.unlink()
                outside.unlink()
                path.write_bytes(content)
                path.chmod(0o600)
        moved = self.parent / "outside-dir"
        self.dest.rename(moved)
        self.dest.symlink_to(moved, target_is_directory=True)
        self.require_refused(self.run_guide())
        self.dest.unlink()
        moved.rename(self.dest)
        self.verify(OLD)

    def test_r11_concurrent_install_lock(self):
        import fcntl
        self.install_old()
        lock = self.parent / ".dev-workflow-p17.install.lock"
        lock.touch(mode=0o600)
        with lock.open("r+b") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            self.require_refused(self.run_guide())
        self.verify(OLD)
        self.require_success(self.run_guide())

    def test_r11_rename_failure_restores_old(self):
        self.install_old()
        p = self.run_guide(inject=("    os.rename(stage, dest)",
                                   '    raise OSError("synthetic second rename failure")'))
        self.require_refused(p)
        self.assertIn("old placement restored", p.stderr)
        self.verify(OLD)
        self.require_success(self.run_guide())
        self.verify(self.new)

    def test_r11_interruption_between_renames_recovery(self):
        self.install_old()
        p = self.run_guide(inject=("    os.rename(stage, dest)", "    os._exit(99)"))
        self.assertEqual(p.returncode, 99)
        self.assertFalse(self.dest.exists())
        backup, = self.backups()
        self.verify(OLD, backup)
        self.require_refused(self.run_guide())
        self.require_refused(self.run_guide(mode="recover", new=OLD,
                                           backup=str(backup) + "-wrong"))
        self.require_success(self.run_guide(mode="recover", new=OLD, backup=str(backup)))
        self.verify(OLD)
        self.verify(OLD, backup)
        self.require_success(self.run_guide())
        self.verify(self.new)

    def test_r11_post_replacement_mismatch_preserves_backup(self):
        self.install_old()
        p = self.run_guide(inject=("    os.rename(stage, dest)",
                                   '    os.rename(stage, dest)\n'
                                   '    (dest / marker).write_bytes(b"synthetic mismatch")'))
        self.require_refused(p)
        backup, = self.backups()
        self.verify(OLD, backup)
        self.require_refused(self.run_guide())
        self.assertEqual(self.marker.read_bytes(), b"synthetic mismatch")
        self.assertEqual(self.runtime.read_bytes(), self.new_data)

    def test_r11_stale_marker_repair_with_real_historical_backup_shape(self):
        self.install_old()
        self.runtime.write_bytes(self.new_data)
        name = ".p17-before.A1B2C3"
        historical = self.runtime.parent / name
        historical.write_bytes(self.old_data)
        historical.chmod(0o600)
        self.require_refused(self.run_guide())
        self.require_refused(self.run_guide(old=self.new))
        self.require_refused(self.run_guide(mode="repair"))
        historical.write_bytes(b"not matching old")
        self.require_refused(self.run_guide(mode="repair", legacy_backup=name))
        historical.write_bytes(self.old_data)
        self.require_success(self.run_guide(mode="repair", legacy_backup=name))
        self.verify(self.new)
        saved, = self.backups()
        self.assertEqual((saved / "REVIEWED_SHA").read_bytes(), (OLD + "\n").encode())
        self.assertEqual((saved / REL).read_bytes(), self.new_data)
        self.assertEqual((saved / "tools" / name).read_bytes(), self.old_data)
        self.require_success(self.run_guide(mode="repair", legacy_backup=name))
        self.assertEqual(self.backups(), [saved])

    def test_r11_stale_marker_repair_without_backup_and_interrupted_repair(self):
        self.install_old()
        self.runtime.write_bytes(self.new_data)
        self.require_refused(self.run_guide())
        # Both old and actual reviewed versions must be verified, no invented attribution.
        self.require_refused(self.run_guide(mode="repair", old=self.new))
        self.marker.write_bytes(b"invalid")
        self.require_refused(self.run_guide(mode="repair"))
        self.marker.write_bytes((OLD + "\n").encode())
        p = self.run_guide(mode="repair", inject=("    os.rename(stage, dest)", "    os._exit(99)"))
        self.assertEqual(p.returncode, 99)
        self.assertFalse(self.dest.exists())
        backup, = self.backups()
        self.require_success(self.run_guide(mode="repair", backup=str(backup)))
        self.verify(self.new)
        self.assertEqual((backup / "REVIEWED_SHA").read_bytes(), (OLD + "\n").encode())
        self.assertEqual((backup / REL).read_bytes(), self.new_data)

    def test_r11_wrong_owner_fails_without_owner_privilege(self):
        self.install_old()
        # CI cannot chown to another uid. Simulate precisely the lstat result
        # returned by the OS for a non-owner file while leaving real HOME untouched.
        before = '    s = path.lstat()\n    require(stat.S_ISREG'
        after = ('    s = path.lstat()\n'
                 '    if path == dest / marker:\n'
                 '        values = list(s)\n'
                 '        values[4] = uid + 1\n'
                 '        s = os.stat_result(values)\n'
                 '    require(stat.S_ISREG')
        p = self.run_guide(inject=(before, after))
        self.require_refused(p)
        self.assertIn("file owner/type/link", p.stderr)
        self.verify(OLD)

    def test_r11_installed_normal_detail_json_entrypoint(self):
        import importlib.util
        from io import StringIO
        import json
        from unittest.mock import patch
        from test_project_schedule_status import ScheduleStatusTests, NOW
        self.install_old()
        self.require_success(self.run_guide())
        spec = importlib.util.spec_from_file_location("p17_installed_fixture", self.runtime)
        installed = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {spec.name: installed}):
            # Avoid pycache in the exact installed file set.
            with patch.object(sys, "dont_write_bytecode", True):
                spec.loader.exec_module(installed)
            original_observe = installed.observe
            for args in ([], ["--days", "7"], ["--json"], ["--days", "7", "--json"]):
                with self.subTest(args=args):
                    fixture = ScheduleStatusTests().normal()
                    def observe(*, days, progress=None):
                        api = installed.PublicAPI(detail=days is not None, opener=fixture,
                                                  utcnow=lambda: NOW, clock=lambda: 0, progress=progress)
                        return original_observe(days=days, api=api, now=NOW)
                    with patch.object(installed, "observe", side_effect=observe), \
                            patch("sys.stdout", new_callable=StringIO) as out, \
                            patch("sys.stderr", new_callable=StringIO) as err:
                        self.assertEqual(installed.main(args), 0)
                    self.assertIn("観測終了", err.getvalue())
                    self.assertNotIn("観測終了", out.getvalue())
                    if "--json" in args:
                        report = json.loads(out.getvalue())
                        self.assertFalse(report["partial"])
                        self.assertEqual(report["api_calls"], len(fixture.requests))
                    else:
                        self.assertIn("API合計:", out.getvalue())
                        if "--days" in args:
                            self.assertIn("直近7日間", out.getvalue())
        self.verify(self.new)

    def _isolated_help(self):
        hostile = self.home / "hostile"
        hostile.mkdir(exist_ok=True)
        for module in ("json", "argparse", "urllib", "project_api_budget",
                       "project_public_budget", "project_public_budget_core", "api_budget"):
            (hostile / (module + ".py")).write_text(
                'raise RuntimeError("unexpected external import")', encoding="utf-8")
        env = dict(os.environ, HOME=str(self.home), PYTHONPATH=str(hostile),
                   PYTHONUSERBASE=str(hostile))
        for args in ([], ["--days", "7"], ["--json"]):
            result = subprocess.run(
                ["/usr/bin/python3", "-I", "-B", str(self.runtime), *args, "--help"],
                cwd=hostile, env=env, capture_output=True, timeout=5)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(b"--days", result.stdout)

    def _reviewed_r4_transition(self, sha):
        # The complete public history is required by check.yml fetch-depth: 0.
        # Running against the base itself before the implementation commit
        # cannot constitute an upgrade from that same version.
        if sha == self.new:
            self.skipTest("R4 upgrade requires a newer committed HEAD")
        self.install_old(sha=sha)
        self.verify(sha)
        self._isolated_help()
        self.require_success(self.run_guide(old=sha))
        self.verify(self.new)
        self._isolated_help()
        previous, = self.backups()
        self.verify(sha, previous)
        self.require_success(self.run_guide(old=self.new, new=sha))
        self.verify(sha)
        self.verify(sha, previous)
        self._isolated_help()

    def test_r4_reviewed_pr67_to_head_and_rollback_isolated(self):
        self.assertEqual(tree(REVIEWED_P17), "4bc2ef3832a1420ccf2ec3b8bf7a91759cce2e32")
        self._reviewed_r4_transition(REVIEWED_P17)

    def test_r4_merged_main_to_head_and_rollback_isolated(self):
        self.assertEqual(tree(MERGED_BASE), "723a30e17d85278de5d5b2dad4a18b5163b6ac1c")
        self._reviewed_r4_transition(MERGED_BASE)

    def test_r7_reviewed_pr72_to_head_and_rollback_isolated(self):
        self.assertEqual(tree(REVIEWED_PR72), "2c5358b82eab342e4dbb1c4e41aa853b17e1341e")
        self._reviewed_r4_transition(REVIEWED_PR72)

    def test_r89_owner_88d70c0_to_head_and_rollback_isolated(self):
        sha = "88d70c09cefd4177f94665674121d526d2ef9e12"
        self.assertEqual(tree(sha), "b4308cc51cb11e163c5e5e5dd29061597288b8d4")
        self._reviewed_r4_transition(sha)
