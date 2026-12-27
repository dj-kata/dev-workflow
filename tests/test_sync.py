from contextlib import redirect_stderr
from io import StringIO
import shutil
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tools import sync


def git(repo, *args):
    return subprocess.check_output(["git", "-c", "user.name=Test", "-c",
                                    "user.email=test@example.invalid", "-c",
                                    "core.autocrlf=false", *args], cwd=repo).strip().decode()


def state(root):
    return {p.relative_to(root): p.read_bytes() for p in root.rglob("*")
            if p.is_file() and ".git" not in p.parts}


class Sync(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.src, self.dst = [Path(tmp.name).resolve() / n for n in ("管理 元", "導入 先")]
        for repo in (self.src, self.dst):
            repo.mkdir()
            git(repo, "init", "-q")
        self.w = self.src / "workflow"
        self.w.mkdir()
        self.base = self.dst / "docs/development"
        self.meta = self.base / sync.META
        self.readme = self.base / "README.md"
        for n in ("README", "handoff", "issue-workflow", "旧 文書"):
            (self.w / (n + ".md")).write_bytes(b"old\n")
        self.old = self.commit("1.0.0-dev.1")
        git(self.src, "tag", "test-old")
        self.patch = patch.object(sync, "ROOT", self.src)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def commit(self, version):
        (self.src / "VERSION").write_text(version)
        git(self.src, "add", ".")
        git(self.src, "commit", "-qm", version)
        return git(self.src, "rev-parse", "HEAD")

    def update(self):
        (self.w / "旧 文書.md").unlink()
        (self.w / "README.md").write_bytes(b"new")
        (self.w / "add.md").write_bytes(b"added")
        return self.commit("1.1.0-dev.1")

    def call(self, *args, target=None):
        with patch("sys.argv", ["sync", "--target", str(target or self.dst), *args]):
            return sync.run()

    def reject(self, reason, *args, **kwargs):
        def protected():
            index = self.dst / ".git/index"
            return (state(self.dst), state(self.src),
                    index.read_bytes() if index.exists() else None,
                    list(self.dst.glob(".workflow-*")))

        before = protected()
        with self.assertRaisesRegex(ValueError, reason):
            self.call(*args, **kwargs)
        self.assertEqual(before, protected())

    def test_version_classes(self):
        for version in ("1.0.0-dev.1", "1.0.0-alpha.1", "1.0.0-beta.1", "1.0.0-rc.1",
                        "1.0.0", "1.0.1", "1.1.0", "2.0.0"):
            with self.subTest(version=version):
                ref = self.old if version == "1.0.0-dev.1" else self.commit(version)
                self.assertEqual(self.call("--ref", ref), 0)
                info = json.loads(self.meta.read_bytes())
                self.assertEqual(info["status"], "development" if "-" in version else "stable")
                self.assertEqual(info["source_commit"], ref)
                self.assertEqual(info["version"], version)
                self.assertEqual(self.call("--check", "--ref", ref), 0)
        self.call("--ref", self.old)
        self.assertEqual(self.call("--check", "--ref", self.old), 0)

    def test_tag_independence(self):
        sha = self.commit("1.0.0")
        self.call("--ref", sha)
        before = state(self.dst)
        git(self.src, "tag", "-a", "v1.0.0", "-m", "test", sha)
        git(self.src, "tag", "rc-name", sha)
        for ref in ("v1.0.0", sha, "rc-name"):
            with self.subTest(ref=ref):
                self.assertEqual(self.call("--check", "--ref", ref), 0)
                self.call("--ref", ref)
                self.assertEqual(before, state(self.dst))
        clone = self.src.parent / "without-tags"
        git(self.src, "clone", "-q", "--no-tags", "--no-hardlinks", str(self.src), str(clone))
        self.assertEqual(git(clone, "tag"), "")
        with patch.object(sync, "ROOT", clone):
            self.assertEqual(self.call("--check", "--ref", sha), 0)
            self.assertEqual(before, state(self.dst))

    def test_invalid_versions(self):
        self.committed_install()
        for version in ("1.0", "01.0.0", "1.0.01", "1.0.0-", "1.0.0-rc..1",
                        "1.0.0-01", "1.0.0-rc_1", "1.0.0+build", " 1.0.0", "v1.0.0"):
            with self.subTest(version=version):
                self.commit(version)
                self.assertEqual(self.call("--ref", self.old, "--check"), 0)
                self.reject("VERSION不正")

    def test_forged_metadata(self):
        self.committed_install()
        for version, wrong in (("development", ["stable", "untagged"]), ("stable", ["development"])):
            if version == "stable":
                self.commit("1.0.0")
                self.call()
            original = self.meta.read_bytes()
            info = json.loads(original)
            self.assertEqual(info["status"], version)
            cases = [({"status": value}, "旧コミットが不一致") for value in wrong + ["unknown"]]
            cases.extend([({"source_commit": "invalid"}, "SHA不正"),
                          ({"schema_version": True}, "schema_version不正"),
                          ({"files": dict(info["files"], **{"README.md": "0" * 64})},
                           "旧コミットが不一致")])
            if version == "stable":
                for change in ({"files": {}}, {"version": "1.0.1"}, {"extra": "forged"},
                               {"source_commit": self.old}, {"source_repository": "other"}):
                    cases.append((dict(change, status="untagged"), "旧コミットが不一致"))
            for fields, reason in cases:
                with self.subTest(version=version, fields=fields):
                    self.assertEqual(self.call("--check"), 0)
                    try:
                        self.meta.write_bytes(sync.encode_meta(dict(info, **fields)))
                        self.reject(reason)
                    finally:
                        self.meta.write_bytes(original)

    def test_real_legacy_tool(self):
        # 初版準備前の固定済み実装を一時リポジトリにだけ展開する。
        root = Path(sync.__file__).resolve().parents[1]
        old = "5455627fc48b98c5b00ac60ad082372642361fe7"
        script = self.src / "tools/sync.py"
        script.parent.mkdir()
        script.write_bytes(subprocess.check_output(
            ["git", "show", old + ":tools/sync.py"], cwd=root))
        sha = self.commit("1.0.0")
        cli = [sys.executable, str(script), "--target", str(self.dst), "--ref", sha]
        subprocess.run(cli, check=True, capture_output=True)
        legacy = json.loads(self.meta.read_bytes())
        self.assertEqual(legacy["status"], "untagged")
        git(self.dst, "add", ".")
        git(self.dst, "commit", "-qm", "legacy")
        before = state(self.dst)
        index = self.dst / ".git/index"
        saved = index.read_bytes()
        self.assertEqual(self.call("--check"), 1)
        self.assertEqual(self.call("--dry-run"), 0)
        self.assertEqual(before, state(self.dst))
        self.assertEqual(index.read_bytes(), saved)
        self.readme.write_bytes(b"local")
        self.reject("README.md: ローカル変更")
        self.readme.write_bytes(before[self.readme.relative_to(self.dst)])
        self.call()
        self.assertEqual(json.loads(self.meta.read_bytes()), dict(legacy, status="stable"))
        self.assertEqual(self.call("--check"), 0)
        self.assertEqual(index.read_bytes(), saved)
        # Gitのstatキャッシュ更新を避け、追加・削除も含め全ファイルを直接比較。
        expected = dict(before)
        expected[self.meta.relative_to(self.dst)] = sync.encode_meta(dict(legacy, status="stable"))
        self.assertEqual(state(self.dst), expected)
        self.assertEqual(index.read_bytes(), saved)
        self.assertEqual(subprocess.run(cli + ["--check"], capture_output=True).returncode, 2)
        self.assertEqual(index.read_bytes(), saved)

    def test_initial_distribution(self):
        root = Path(sync.__file__).resolve().parents[1]
        ref = "aec00b74ae4f4b4f6592b88f1af5e330ef363b79"
        with patch.object(sync, "ROOT", root):
            self.call("--ref", ref)
            # 試験導入時にコミットされた管理JSONのSHA-256
            self.assertEqual(hashlib.sha256(self.meta.read_bytes()).hexdigest(),
                             "d6cf62b350a5960bbee182c1dd74ebb953b6c70962f5147652e1f9919a5de67a")
            before = state(self.dst)
            self.assertEqual(self.call("--ref", ref, "--check"), 0)
            self.call("--ref", ref)
            self.assertEqual(before, state(self.dst))
            self.readme.write_bytes(b"local")
            self.reject("README.md: ローカル変更", "--ref", ref)

    def test_lifecycle(self):
        for n in ("AGENTS.md", "work"):
            (self.dst / n).write_bytes(b"mine")
        (self.w / "README.md").write_bytes(b"dirty")
        (self.src / "VERSION").write_bytes(b"dirty")
        before = state(self.dst)
        self.assertEqual(self.call("--dry-run"), 0)
        self.assertEqual(self.call("--check"), 1)
        self.assertEqual(state(self.dst), before)
        self.call()
        initial = state(self.dst)
        self.assertEqual(self.readme.read_bytes(), b"old\n")
        self.assertEqual(self.call("--check"), 0)
        self.call()
        self.assertEqual(state(self.dst), initial)
        info = json.loads(self.meta.read_bytes())
        self.assertEqual(info["source_commit"], self.old)
        self.assertEqual(info["version"], "1.0.0-dev.1")
        self.assertEqual(info["files"], {p.as_posix(): hashlib.sha256(b).hexdigest()
                                         for p, b in state(self.base).items()
                                         if p.name != sync.META})
        self.update()
        self.call()
        self.assertFalse((self.base / "旧 文書.md").exists())
        self.assertEqual(self.readme.read_bytes(), b"new")
        self.assertEqual((self.base / "add.md").read_bytes(), b"added")
        self.call("--ref", "test-old")
        self.assertEqual(state(self.dst), initial)
        self.call()
        self.call("--ref", self.old)
        self.assertEqual(state(self.dst), initial)
        for p, b in before.items():
            self.assertEqual((self.dst / p).read_bytes(), b)
        self.readme.write_bytes(b"old\r\n")
        self.assertEqual(self.call("--ref", self.old, "--check"), 0)
        self.call("--ref", self.old)
        self.assertEqual(self.readme.read_bytes(), b"old\r\n")

    def test_conflicts(self):
        self.assertEqual(self.call("--check"), 1)
        self.base.mkdir(parents=True)
        self.readme.write_bytes(b"mine")
        self.reject("README.md: 未管理")

    def test_local_edits(self):
        self.call()
        self.update()
        extra = self.base / "mine.md"
        extra.write_bytes(b"keep")
        for path in (self.readme, self.base / "旧 文書.md"):
            with self.subTest(path=path):
                self.assertEqual(self.call("--check", "--ref", self.old), 0)
                original = path.read_bytes()
                try:
                    path.write_bytes(b"edited")
                    self.reject(re.escape(path.name) + ": ローカル変更")
                finally:
                    path.write_bytes(original)

    def test_invalid_metadata(self):
        self.call()
        (self.base / "mine.md").write_bytes(b"keep")
        original = self.meta.read_bytes()
        info = json.loads(original)
        cases = [
            ("管理JSON", b"{", "管理JSON"),
            ("schema", dict(info, schema_version=2), "schema_version"),
            ("version", dict(info, version="wrong"), "旧コミットが不一致"),
            ("commit", dict(info, source_commit="0" * 40), "Git失敗.*rev-parse"),
            ("mine", dict(info, files={"mine.md": hashlib.sha256(b"keep").hexdigest()}),
             "旧コミットが不一致"),
        ]
        for name in ("../x.md", "/abs.md", "C:evil.md", "C:/abs.md", "NUL.md"):
            cases.append((name, dict(info, files={name: "0" * 64}), "不正なパス"))
        for label, forged, reason in cases:
            with self.subTest(label=label):
                self.assertEqual(self.call("--check"), 0)
                try:
                    data = forged if isinstance(forged, bytes) else json.dumps(forged).encode()
                    self.meta.write_bytes(data)
                    self.reject(reason)
                finally:
                    self.meta.write_bytes(original)

    def test_invalid(self):
        self.assertEqual(self.call("--check"), 1)
        self.reject("Git失敗.*missing", "--ref", "missing")
        self.reject("管理元への同期禁止", target=self.src)
        self.reject("Gitルート", target=self.w)
        self.reject("Gitルート", target=self.dst / "absent")
        cli = ["python", "tools/sync.py", "--target", str(self.dst)]
        result = subprocess.run(cli + ["--check", "--ref", "missing"], capture_output=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn(b"missing", result.stderr)

    def test_link(self):
        self.assertEqual(self.call("--check"), 1)
        outside = self.src / "outside"
        outside.mkdir()
        link = self.dst / "docs"
        if os.name == "nt":
            subprocess.check_call(["cmd", "/c", "mklink", "/J", str(link), str(outside)])
        else:
            link.symlink_to(outside, target_is_directory=True)
        self.reject("リンク禁止")
        self.assertEqual(list(outside.iterdir()), [])

    def assert_distribution(self, ref):
        info = json.loads(self.meta.read_bytes())
        expected = {p.as_posix(): data for p, data in self.sources[ref].items()}
        actual = {p.as_posix(): data for p, data in state(self.base).items()
                  if p.name not in (sync.META, "private.md")}
        self.assertEqual(actual, expected)
        self.assertEqual(info["source_commit"], ref)
        self.assertEqual(info["version"], git(self.src, "show", ref + ":VERSION"))
        self.assertEqual(info["files"], {name: hashlib.sha256(data).hexdigest()
                                         for name, data in expected.items()})
        self.assertEqual(self.call("--ref", ref, "--check"), 0)

    def committed_install(self):
        self.sources = {self.old: state(self.w)}
        self.base.mkdir(parents=True)
        for name in ("AGENTS.md", "local", "staged", "docs/development/private.md"):
            (self.dst / name).write_bytes(b"project")
        self.assertEqual(self.call("--ref", self.old), 0)
        git(self.dst, "add", ".")
        git(self.dst, "commit", "-qm", "initial install")
        self.assert_distribution(self.old)
        (self.dst / "local").write_bytes(b"unstaged edit")
        (self.dst / "staged").write_bytes(b"staged edit")
        git(self.dst, "add", "staged")

    def sync_version(self, ref):
        index = self.dst / ".git/index"
        saved = index.read_bytes()
        self.assertEqual(self.call("--ref", ref), 0)
        self.assert_distribution(ref)
        before = state(self.dst)
        self.assertEqual(self.call("--ref", ref), 0)
        self.assertEqual(before, state(self.dst))
        self.assertEqual(index.read_bytes(), saved)
        self.assertEqual((self.dst / "AGENTS.md").read_bytes(), b"project")
        self.assertEqual((self.base / "private.md").read_bytes(), b"project")
        self.assertEqual((self.dst / "local").read_bytes(), b"unstaged edit")
        self.assertEqual((self.dst / "staged").read_bytes(), b"staged edit")
        self.assertEqual(git(self.dst, "show", ":staged"), "staged edit")
        self.assertEqual(git(self.dst, "show", "HEAD:staged"), "project")
        self.assertFalse(list(self.dst.glob(".workflow-*")))

    def test_rollback_after_deletion(self):
        self.committed_install()
        new = self.update()
        self.sources[new] = state(self.w)
        self.sync_version(new)
        removed = self.base / "旧 文書.md"
        self.assertFalse(removed.exists())
        self.assert_git_conflict(removed, "作業ツリー削除", "--ref", self.old)
        git(self.dst, "add", "-A", "--", "docs/development")
        self.assert_distribution(new)
        self.assert_git_conflict(removed, "ステージ済み削除", "--ref", self.old)
        git(self.dst, "commit", "-qm", "update", "--only", "--", "docs/development")
        self.sync_version(self.old)
        self.assertEqual(removed.read_bytes(), b"old\n")
        self.assertFalse((self.base / "add.md").exists())
        git(self.dst, "add", "-A", "--", "docs/development")
        git(self.dst, "commit", "-qm", "rollback", "--only", "--", "docs/development")
        self.sync_version(new)

    def test_content_only_rollback(self):
        self.committed_install()
        (self.w / "README.md").write_bytes(b"content only")
        new = self.commit("1.0.0-dev.2")
        self.sources[new] = state(self.w)
        self.sync_version(new)
        self.sync_version(self.old)

    def assert_git_conflict(self, path, reason, *args):
        before = state(self.dst)
        index = self.dst / ".git/index"
        saved = index.read_bytes()
        for mode in ([], ["--dry-run"], ["--check"]):
            with self.subTest(mode=mode):
                with self.assertRaisesRegex(ValueError, reason) as error:
                    self.call(*mode, *args)
                self.assertIn(path.name, str(error.exception))
                self.assertEqual(state(self.dst), before)
                self.assertEqual(index.read_bytes(), saved)
                self.assertFalse(list(self.dst.glob(".workflow-*")))

    def staged_file(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"user")
        git(self.dst, "add", ".")

    def test_unstaged_deletion(self):
        self.staged_file(self.readme)
        git(self.dst, "commit", "-qm", "base")
        self.readme.unlink()
        self.assert_git_conflict(self.readme, "作業ツリー削除")

    def test_staged_deletion(self):
        self.staged_file(self.readme)
        git(self.dst, "commit", "-qm", "base")
        git(self.dst, "rm", "-q", str(self.readme))
        self.assert_git_conflict(self.readme, "ステージ済み削除")

    def test_deleted_addition(self):
        self.staged_file(self.readme)
        self.readme.unlink()
        self.assert_git_conflict(self.readme, "作業ツリー削除")

    def test_new_version_collision(self):
        self.call()
        path = self.base / "add.md"
        self.staged_file(path)
        git(self.dst, "commit", "-qm", "base")
        self.assertEqual(self.call("--check"), 0)
        self.update()
        path.unlink()
        self.assert_git_conflict(path, "作業ツリー削除")

    def test_unmerged(self):
        self.staged_file(self.readme)
        git(self.dst, "commit", "-qm", "base")
        git(self.dst, "switch", "-qc", "left")
        self.readme.write_bytes(b"left")
        git(self.dst, "commit", "-qam", "left")
        git(self.dst, "switch", "-qc", "right", "HEAD~")
        self.readme.write_bytes(b"right")
        git(self.dst, "commit", "-qam", "right")
        with self.assertRaises(subprocess.CalledProcessError):
            git(self.dst, "merge", "left")
        self.assertTrue(git(self.dst, "ls-files", "-u"))
        self.assert_git_conflict(self.readme, "未解決のマージ競合")

    def test_unrelated_changes(self):
        for name in ("staged", "local", "deleted"):
            self.staged_file(self.dst / name)
        git(self.dst, "commit", "-qm", "base")
        (self.dst / "staged").write_bytes(b"stage")
        git(self.dst, "add", "staged")
        (self.dst / "local").write_bytes(b"local")
        (self.dst / "deleted").unlink()
        index = self.dst / ".git/index"
        saved = index.read_bytes()
        self.call()
        self.update()
        self.call()
        self.call("--ref", self.old)
        self.assertEqual(self.call("--check", "--ref", self.old), 0)
        self.assertEqual(index.read_bytes(), saved)
        self.assertEqual((self.dst / "staged").read_bytes(), b"stage")
        self.assertEqual((self.dst / "local").read_bytes(), b"local")
        self.assertFalse((self.dst / "deleted").exists())

    def transaction(self):
        self.call()
        self.update()
        (self.base / "mine.md").write_bytes(b"keep")
        return sync.plan(self.base, sync.snapshot("HEAD"))

    def test_replace_boundaries(self):
        changes = self.transaction()
        before = state(self.dst)
        original = Path.replace
        # 新規、更新、削除、最後の管理情報について実移動の前後に注入。
        for path, raw, data in changes:
            for phase, enabled in (("backup", raw is not None), ("install", data is not None)):
                if not enabled:
                    continue
                for after in (False, True):
                    for error in (KeyboardInterrupt, OSError):
                        with self.subTest(path=path, phase=phase, after=after, error=error):
                            def inject(src, dst):
                                hit = (src == path if phase == "backup"
                                       else dst == path and src.name.isdigit())
                                if hit and not after:
                                    raise error("before")
                                result = original(src, dst)
                                if hit:
                                    raise error("after")
                                return result

                            with patch.object(Path, "replace", inject):
                                with self.assertRaisesRegex(error, "after" if after else "before"):
                                    sync.apply(self.dst, changes)
                            self.assertEqual(before, state(self.dst))
                            self.assertFalse(list(self.dst.glob(".workflow-*")))
        self.call()
        self.assertEqual(self.call("--check"), 0)

    def test_interrupted_rollback(self):
        changes = self.transaction()
        before = state(self.dst)
        original = Path.replace
        for first, second in [(OSError, OSError), (OSError, KeyboardInterrupt),
                              (KeyboardInterrupt, KeyboardInterrupt)]:
            with self.subTest(first=first, second=second):
                def inject(src, dst):
                    if dst == self.meta:
                        if src.name.isdigit():
                            raise first("write")
                        raise second("restore")
                    return original(src, dst)

                with patch.object(Path, "replace", inject), redirect_stderr(StringIO()) as log:
                    with self.assertRaisesRegex(second, "restore") as caught:
                        sync.apply(self.dst, changes)
                self.assertIsInstance(caught.exception.__context__, first)
                work, = self.dst.glob(".workflow-*")
                self.assertIn(str(work), log.getvalue())
                paths = json.loads((work / "paths.json").read_bytes())
                for i, (p, raw, _) in enumerate(changes):
                    self.assertEqual(self.dst / paths[i], p)
                    if raw is not None:
                        self.assertEqual((work / f"old-{i}").read_bytes(), raw)
                undo = [(*change, work / f"old-{i}") for i, change in enumerate(changes)]
                sync.rollback(undo, [])
                shutil.rmtree(work)
                self.assertEqual(state(self.dst), before)
        self.call()
        self.assertEqual(self.call("--check"), 0)

    def test_prepare_and_cleanup(self):
        changes = self.transaction()
        before = state(self.dst)
        with patch.object(Path, "write_bytes", side_effect=OSError("prepare")):
            with self.assertRaisesRegex(OSError, "prepare"):
                sync.apply(self.dst, changes)
        self.assertEqual(state(self.dst), before)
        self.assertFalse(list(self.dst.glob(".workflow-*")))
        with patch.object(shutil, "rmtree", side_effect=OSError("cleanup")), redirect_stderr(StringIO()) as log:
            sync.apply(self.dst, changes)
        work, = self.dst.glob(".workflow-*")
        self.assertIn("後片付け失敗", log.getvalue())
        saved = state(work)
        self.call()
        self.assertEqual(self.call("--check"), 0)
        self.assertEqual(state(work), saved)

    def test_recovery(self):
        self.call()
        self.update()
        before = state(self.dst)
        replace = Path.replace

        def fail(path, dest):
            if dest == self.meta and path.name.isdigit():
                raise OSError("injected")
            return replace(path, dest)

        with patch.object(Path, "replace", fail):
            with self.assertRaisesRegex(OSError, "injected"):
                self.call()
        self.assertEqual(state(self.dst), before)


class Docs(unittest.TestCase):
    def test_distribution(self):
        files = sync.snapshot("HEAD")
        self.assertEqual(set(files) - {sync.META},
                         {p.as_posix() for p in state(sync.ROOT / "workflow")})
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for name, data in files.items():
                path = root / name
                path.parent.mkdir(exist_ok=True)
                path.write_bytes(data)
            for base in (sync.ROOT / "workflow", root):
                for doc in base.rglob("*.md"):
                    for url in re.findall(r'\]\(([^)]+)\)', doc.read_text(encoding="utf8")):
                        if not url.startswith("https://"):
                            self.assertTrue((doc.parent / url).exists(), url)
