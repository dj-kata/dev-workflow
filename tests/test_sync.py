import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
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

    def reject(self, **kwargs):
        before = state(self.dst)
        with self.assertRaises((ValueError, OSError)):
            self.call(**kwargs)
        self.assertEqual(before, state(self.dst))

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
        self.base.mkdir(parents=True)
        self.readme.write_bytes(b"mine")
        self.reject()
        self.readme.unlink()
        self.call()
        self.update()
        extra = self.base / "mine.md"
        extra.write_bytes(b"keep")
        self.readme.write_bytes(b"local")
        self.reject()
        self.readme.write_bytes(b"old\n")
        (self.base / "旧 文書.md").write_bytes(b"edited")
        self.reject()
        info = json.loads(self.meta.read_bytes())
        self.meta.write_bytes(b"{")
        self.reject()
        for name in ("../x.md", "C:evil.md", "NUL.md", "mine.md"):
            forged = dict(info, files={name: hashlib.sha256(b"keep").hexdigest()})
            self.meta.write_text(json.dumps(forged))
            self.reject()

    def test_invalid(self):
        with self.assertRaises(ValueError):
            self.call("--ref", "missing")
        self.reject(target=self.src)
        self.reject(target=self.w)
        self.reject(target=self.dst / "absent")
        with patch.object(sync, "ROOT", Path(sync.__file__).resolve().parents[1]):
            cli = ["python", "tools/sync.py", "--target", str(self.dst)]
            self.assertEqual(subprocess.call(cli + ["--check", "--ref", "missing"]), 2)

    def test_link(self):
        outside = self.src / "outside"
        outside.mkdir()
        link = self.dst / "docs"
        if os.name == "nt":
            subprocess.check_call(["cmd", "/c", "mklink", "/J", str(link), str(outside)])
        else:
            link.symlink_to(outside, target_is_directory=True)
        self.reject()
        self.assertEqual(list(outside.iterdir()), [])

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
