"""Synthetic Git objects and transport boundary tests, never a real ledger token."""
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
import os
import subprocess
import unittest

from tools import project_request_git as transport
from tools.project_request_ledger import GitHubLedgerAPI, Ledger, LedgerError, Record


D = "1" * 64


class LocalFixture:
    def __init__(self, directory, count=2):
        self.root = Path(directory)
        self.repo = self.root / "source.git"
        self.git("init", "--bare", "--template=")
        commands = bytearray()
        mark = 1
        def commit(record=None):
            nonlocal mark
            commands.extend(f"commit refs/heads/sample\nmark :{mark}\n"
                            "committer Test <test@example.invalid> 1700000000 +0000\n"
                            "data 6\nappend\n".encode())
            if mark > 1:
                commands.extend(f"from :{mark-1}\n".encode())
            if record is not None:
                raw = record.encode()
                commands.extend(f"M 100644 inline {record.path}\ndata {len(raw)}\n".encode())
                commands.extend(raw)
                commands.extend(b"\n")
            commands.extend(b"\n")
            mark += 1
        commit()
        for ident in range(1, count+1):
            commit(Record(ident, D, ident+1, "started", target_key=f"{ident:064x}", request_created_at="2026-12-27T00:00:00.000000Z", apply=True))
            commit(Record(ident, D, ident+1, "succeeded", target_key=f"{ident:064x}", request_created_at="2026-12-27T00:00:00.000000Z", apply=True))
        self.git("fast-import", "--quiet", data=bytes(commands))
        self.head = self.git("rev-parse", "refs/heads/sample").decode().strip()
        self.chain = self.git("rev-list", "--reverse", self.head).decode().splitlines()
        self.anchor = self.chain[0]

    def git(self, *args, data=None):
        env = {**transport._environment(self.root),
               "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.invalid",
               "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.invalid"}
        return subprocess.run(["git", "--git-dir=" + str(self.repo), *args],
                              input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              env=env, check=True).stdout

    def tree_sha(self, commit):
        return self.git("rev-parse", commit + "^{tree}").decode().strip()

    def commit_tree(self, tree, parent):
        return self.git("commit-tree", tree, "-p", parent, data=b"test\n").decode().strip()

    def local_fetch(self, dest, env, remote):
        # Fixture-only local object transfer; production transport never
        # allows a file URL. No real HTTP or token is used.
        subprocess.run(["git", "--git-dir=" + str(dest), "-c", "protocol.file.allow=always",
                        "fetch", "--no-tags", str(self.repo),
                        "refs/heads/sample:" + transport.LOCAL_REF],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       env=transport._environment(dest.parent), check=True)


class LocalAPI:
    def __init__(self, fixture, head=None):
        self.fixture = fixture
        self.tip = head or fixture.head
        self.head_reads = 0
        self.streams = 0

    def head(self):
        self.head_reads += 1
        return self.tip

    @contextmanager
    def reader(self, head):
        self.streams += 1
        yield transport.GitHistoryReader(self.fixture.repo, head)


class GitHistoryTests(unittest.TestCase):
    def start(self, count=2):
        directory = self.enterContext(TemporaryDirectory())
        return LocalFixture(directory, count)

    def test_private_git_history_accepts_verified_stale_terminal_without_started(self):
        fixture = self.start(1)
        # Actual Git tree append of a standalone stale rejection against a
        # previously confirmed apply to this exact synthetic target.
        record = Record(2, D, 3, "stale", target_key=f"{1:064x}",
                        request_created_at="2026-12-26T23:59:59.000000Z", apply=True)
        fixture.git("read-tree", fixture.tree_sha(fixture.head))
        blob = fixture.git("hash-object", "-w", "--stdin", data=record.encode()).decode().strip()
        fixture.git("update-index", "--add", "--cacheinfo", f"100644,{blob},{record.path}")
        tree = fixture.git("write-tree").decode().strip()
        head = fixture.commit_tree(tree, fixture.head)
        snapshot = Ledger(LocalAPI(fixture, head), fixture.anchor).read()
        self.assertEqual(snapshot.terminal[2], record)
        self.assertNotIn(2, snapshot.started)

    def test_fresh_history_matches_ledger_and_head_unchanged_skips_transfer(self):
        fixture = self.start(10)
        api = LocalAPI(fixture)
        book = Ledger(api, fixture.anchor)
        self.assertEqual(book.unresolved(), ())
        self.assertEqual(len(book.read().terminal), 10)
        self.assertEqual((api.head_reads, api.streams), (2, 1))
        fresh = Ledger(LocalAPI(fixture), fixture.anchor, checkpoint=fixture.chain[10])
        self.assertEqual(len(fresh.read().terminal), 10)

    def test_prefix_rollback_and_missing_anchor_rejected(self):
        fixture = self.start()
        api = LocalAPI(fixture)
        book = Ledger(api, fixture.anchor)
        book.read()
        api.tip = fixture.chain[2]
        with self.assertRaises(LedgerError):
            book.read()
        with self.assertRaises(LedgerError):
            Ledger(LocalAPI(fixture, fixture.chain[2]), fixture.anchor,
                   checkpoint=fixture.head).read()
        with self.assertRaises(LedgerError):
            Ledger(LocalAPI(fixture), "f"*40).read()

    def test_historical_empty_directory_not_visible_in_recursive_diff_rejected(self):
        fixture = self.start(1)
        anchor, start, terminal = fixture.chain
        empty = fixture.tree_sha(anchor)
        initial_tree = fixture.tree_sha(start)
        # Add an empty dir alongside the canonical requests tree, then remove
        # it in the next legitimate terminal generation. Raw recursive
        # file diff alone would not show the hidden empty directory.
        lines = fixture.git("ls-tree", initial_tree)
        tree = fixture.git("mktree", data=lines + f"040000 tree {empty}\thidden\n".encode()).decode().strip()
        bad_start = fixture.commit_tree(tree, anchor)
        hidden_then_removed = fixture.commit_tree(fixture.tree_sha(terminal), bad_start)
        with self.assertRaisesRegex(LedgerError, "LEDGER_TREE_TAMPER"):
            Ledger(LocalAPI(fixture, hidden_then_removed), anchor).read()

    def test_modified_or_removed_previous_record_rejected(self):
        fixture = self.start(1)
        anchor, start, terminal = fixture.chain
        # Parent with started+terminal, child rewinds to only started.
        removed = fixture.commit_tree(fixture.tree_sha(start), terminal)
        with self.assertRaises(LedgerError):
            Ledger(LocalAPI(fixture, removed), anchor).read()

    def test_extra_path_executable_and_forged_record_are_rejected(self):
        fixture = self.start(0)
        record = Record(1, D, 1, "started", target_key="1"*64, request_created_at="2026-12-27T00:00:00.000000Z", apply=True)
        for mode, path, data in (
            ("100644", "extra", record.encode()),
            ("100755", record.path, record.encode()),
            ("100644", record.path, b'{"forged":true}\n'),
        ):
            with self.subTest(mode=mode, path=path):
                fixture.git("read-tree", fixture.tree_sha(fixture.anchor))
                blob = fixture.git("hash-object", "-w", "--stdin", data=data).decode().strip()
                fixture.git("update-index", "--add", "--cacheinfo", f"{mode},{blob},{path}")
                tree = fixture.git("write-tree").decode().strip()
                head = fixture.commit_tree(tree, fixture.anchor)
                with self.assertRaises(LedgerError):
                    Ledger(LocalAPI(fixture, head), fixture.anchor).read()

    def test_git_transport_validates_identity_ref_and_temp_cleanup(self):
        fixture = self.start()
        api = GitHubLedgerAPI("synthetic-ledger-token", 123)
        transferred = []
        def fetch(repo, env, remote):
            self.assertEqual(remote, transport.REMOTE)
            transferred.append(repo)
            fixture.local_fetch(repo, env, remote)
        self.addCleanup(api.close)
        with patch.object(api, "_verify_repository") as verify, patch.object(transport, "_fetch", side_effect=fetch):
            with api.reader(fixture.head) as reader:
                self.assertEqual(reader.commit(fixture.head).sha, fixture.head)
                self.assertEqual(verify.call_count, 2)
            with api.reader(fixture.head) as reader:
                self.assertEqual(reader.commit(fixture.head).sha, fixture.head)
            self.assertEqual(verify.call_count, 4)
        self.assertEqual(transferred[0], transferred[1])
        self.assertTrue(transferred[0].exists())
        api.close()
        self.assertFalse(transferred[0].exists())
        with patch.object(api, "_verify_repository"), patch.object(transport, "_fetch", side_effect=fetch):
            with self.assertRaisesRegex(LedgerError, "LEDGER_FETCH_HEAD_CHANGED"):
                with api.reader(fixture.anchor):
                    self.fail("different fetched head was accepted")
        self.assertFalse(transferred[-1].exists())
        self.assertIsNone(api._git_workspace)

    def test_identity_mismatch_before_or_after_fetch_fails_closed(self):
        fixture = self.start()
        api = GitHubLedgerAPI("synthetic-ledger-token", 123)
        with patch.object(api, "_verify_repository", side_effect=LedgerError("identity")),                 patch.object(transport, "_fetch") as fetch:
            with self.assertRaises(LedgerError):
                with api.reader(fixture.head):
                    self.fail("identity mismatch")
            fetch.assert_not_called()
        with patch.object(api, "_verify_repository", side_effect=[None, LedgerError("identity")]),                 patch.object(transport, "_fetch", side_effect=fixture.local_fetch):
            with self.assertRaises(LedgerError):
                with api.reader(fixture.head):
                    self.fail("identity changed after fetch")

    def test_credential_isolation_and_no_redirect_no_checkout(self):
        poison = {"GIT_TRACE": "1", "GIT_CONFIG_PARAMETERS": "malicious",
                  "GIT_CONFIG_COUNT": "99", "GIT_DIR": "bad", "PROJECT_TOKEN": "other",
                  "GITHUB_TOKEN": "ingress", "GIT_ASKPASS": "bad-helper"}
        with patch.dict(os.environ, poison):
            env = transport._environment(Path("temporary"), "synthetic-ledger-token")
        self.assertTrue(all(k not in env for k in poison if k != "GIT_CONFIG_COUNT"))
        self.assertEqual(env["GIT_CONFIG_GLOBAL"], os.devnull)
        options = {env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"]
                   for i in range(int(env["GIT_CONFIG_COUNT"]))}
        self.assertEqual(options["http.followRedirects"], "false")
        self.assertEqual(options["credential.helper"], "")
        self.assertEqual(options["protocol.allow"], "never")
        self.assertEqual(options["protocol.https.allow"], "always")
        with patch.object(transport.subprocess, "Popen") as run,                 patch.object(transport, "_storage_size", return_value=0):
            process = run.return_value
            process.poll.return_value = process.returncode = 0
            transport._fetch(Path("temporary"), env, transport.REMOTE)
        argv = run.call_args.args[0]
        self.assertIn("fetch", argv)
        self.assertNotIn("checkout", argv)
        self.assertNotIn("synthetic-ledger-token", " ".join(argv))
        self.assertFalse(run.call_args.kwargs["shell"])
        self.assertEqual(run.call_args.kwargs["stdout"], subprocess.DEVNULL)
        self.assertEqual(run.call_args.kwargs["stderr"], subprocess.DEVNULL)

    def test_fetch_size_limit_and_nonfixed_remote_stop_before_result(self):
        env = transport._environment(Path("temporary"), "synthetic-token")
        with patch.object(transport.subprocess, "Popen") as run:
            with self.assertRaisesRegex(LedgerError, "LEDGER_FETCH_REMOTE_INVALID"):
                transport._fetch(Path("temporary"), env, "https://unexpected.invalid/repo")
            run.assert_not_called()
        with patch.object(transport.subprocess, "Popen") as run, \
                patch.object(transport, "_storage_size", return_value=transport.MAX_FETCH_STORAGE+1), \
                patch.object(transport.os, "killpg", create=True) as kill:
            process = run.return_value
            process.poll.return_value = None
            with self.assertRaisesRegex(LedgerError, "LEDGER_FETCH_SIZE_LIMIT"):
                transport._fetch(Path("temporary"), env, transport.REMOTE)
            if os.name != "nt":
                kill.assert_called_once()
            else:
                process.kill.assert_called_once()

    def test_fetch_failure_has_no_rest_history_fallback(self):
        fixture = self.start()
        api = GitHubLedgerAPI("synthetic-ledger-token", 123)
        with patch.object(api, "head", return_value=fixture.head),                 patch.object(api, "_verify_repository"),                 patch.object(transport, "_fetch", side_effect=LedgerError("failed")),                 patch.object(api, "commit") as old:
            with self.assertRaises(LedgerError):
                Ledger(api, fixture.anchor).read()
            old.assert_not_called()


if __name__ == "__main__":
    unittest.main()
