"""Offline immutable request-ledger tests. No tokens, network, or Project."""
from dataclasses import replace
import hashlib
import json
import unittest
from unittest.mock import Mock, MagicMock, patch
import urllib.error

from tools import project_request_ledger as ledger
from tools.project_request_ledger import Commit, GitHubLedgerAPI, Ledger as ProductionLedger, LedgerError, Record


D1 = "1" * 64
D2 = "2" * 64
ANCHOR = "a" * 40
EMPTY = "b" * 40


def fixture_metadata(request_id, apply=True):
    return {"target_key": ledger.target_key("dj-kata/sdvx_helper", "issue", request_id),
            "request_created_at": "2026-12-27T00:00:00.000000Z", "apply": apply}


def fixture_record(request_id, digest, run_id, state, recovery_run_id=None):
    return Record(request_id, digest, run_id, state, recovery_run_id,
                  **fixture_metadata(request_id, state != "previewed"))


class Ledger(ProductionLedger):
    def claim(self, request_id, digest, run_id, **metadata):
        return super().claim(request_id, digest, run_id,
                             **(metadata or fixture_metadata(request_id)))


class FakeGit:
    """Model immutable Git objects and non-force branch fast-forward."""
    def __init__(self):
        self.tip = ANCHOR
        self.commits = {ANCHOR: Commit(ANCHOR, EMPTY, (), ())}
        self.trees = {EMPTY: {}}
        self.blobs = {}
        self.writes = []
        self.interleave = None
        self.fail_after_advance = False
        self.fail_before_advance = False
        self.n = 0

    def sha(self, kind):
        self.n += 1
        return hashlib.sha1(f"{kind}-{self.n}".encode()).hexdigest()

    def head(self):
        if self.tip is None:
            raise LedgerError("LEDGER_API_FAILED")
        return self.tip

    def commit(self, sha):
        return self.commits[sha]

    def tree(self, sha):
        return dict(self.trees[sha])

    def blob(self, sha):
        return self.blobs[sha]

    def create_tree(self, base, path, raw):
        key = self.sha("tree")
        blob = hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
        self.blobs[blob] = raw
        self.trees[key] = {**self.trees[base], path: blob}
        self.writes.append(("tree", path, raw))
        return key

    def create_commit(self, parent, tree):
        before = self.trees[self.commits[parent].tree]
        after = self.trees[tree]
        files = tuple(
            (path, "added" if path not in before else "modified", blob)
            for path, blob in after.items() if before.get(path) != blob
        ) + tuple((path, "removed", blob) for path, blob in before.items() if path not in after)
        key = self.sha("commit")
        self.commits[key] = Commit(key, tree, (parent,), files)
        self.writes.append(("commit", key))
        return key

    def advance(self, key, *, before_send=None):
        if self.interleave:
            hook, self.interleave = self.interleave, None
            hook()
        if before_send is not None:
            before_send()
        if self.fail_before_advance:
            self.fail_before_advance = False
            raise LedgerError("LEDGER_API_FAILED")
        if self.commits[key].parents != (self.tip,):
            raise LedgerError("LEDGER_NON_FAST_FORWARD")
        self.tip = key
        self.writes.append(("advance", key))
        if self.fail_after_advance:
            self.fail_after_advance = False
            raise LedgerError("LEDGER_RESPONSE_LOST")

    def raw_append(self, path, raw):
        tree = self.create_tree(self.commits[self.tip].tree, path, raw)
        key = self.create_commit(self.tip, tree)
        self.advance(key)
        return key


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.git = FakeGit()
        self.book = Ledger(self.git, ANCHOR)

    def test_structurally_valid_blob_replacement_under_old_hash_fails(self):
        self.book.claim(5, D1, 10)
        tree = self.git.trees[self.git.commits[self.git.tip].tree]
        key = tree["requests/5/started.json"]
        self.git.blobs[key] = fixture_record(5, D2, 10, "started").encode()
        with self.assertRaises(LedgerError):
            Ledger(self.git, ANCHOR).read()

    def test_history_with_two_concurrent_claims_is_rejected(self):
        self.book.claim(5, D1, 10)
        record = fixture_record(6, D2, 11, "started")
        self.git.raw_append(record.path, record.encode())
        with self.assertRaises(LedgerError):
            Ledger(self.git, ANCHOR).read()

    def test_claim_verified_terminal_and_replay_never_repeat_write(self):
        self.assertEqual(self.book.claim(5, D1, 10), "CLAIMED")
        self.assertEqual(self.book.finish(5, D1, 10, "succeeded"), "FINISHED")
        snapshot = self.book.read()
        self.assertEqual(snapshot.started[5], fixture_record(5, D1, 10, "started"))
        self.assertEqual(snapshot.terminal[5], fixture_record(5, D1, 10, "succeeded"))
        before = list(self.git.writes)
        self.assertEqual(self.book.claim(5, D1, 11), "REPLAY_TERMINAL")
        self.assertEqual(self.book.claim(5, D2, 11), "DIGEST_CONFLICT")
        self.assertEqual(self.book.finish(5, D1, 10, "succeeded"), "REPLAY_TERMINAL")
        self.assertEqual(self.git.writes, before)

    def test_preview_is_distinct_from_apply_and_orphan_is_uncertain(self):
        self.assertEqual(self.book.claim(1, D1, 10, **fixture_metadata(1, False)), "CLAIMED")
        self.assertEqual(self.book.claim(1, D1, 10, **fixture_metadata(1, False)), "UNCERTAIN_STARTED")
        self.assertEqual(Ledger(self.git, ANCHOR).claim(1, D1, 11, **fixture_metadata(1, False)), "UNCERTAIN_STARTED")
        self.book.finish(1, D1, 10, "previewed")
        self.assertEqual(self.book.read().terminal[1].state, "previewed")
        self.assertEqual(self.book.claim(1, D1, 12, **fixture_metadata(1, False)), "REPLAY_TERMINAL")
        with self.assertRaises(LedgerError):
            self.book.finish(1, D1, 10, "succeeded")

    def test_finished_state_requires_claimant_and_terminal(self):
        with self.assertRaises(LedgerError):
            self.book.finish(3, D1, 10, "failed")
        self.book.claim(3, D1, 10)
        for digest, run, state in ((D2, 10, "succeeded"), (D1, 11, "succeeded"),
                                   (D1, 10, "started"), (D1, 10, "bogus")):
            with self.subTest(state=state), self.assertRaises(LedgerError):
                self.book.finish(3, digest, run, state)
        with self.assertRaises(LedgerError):
            self.book.finish(3, D1, 10, "uncertain")
        self.assertEqual(self.book.claim(3, D1, 11), "UNCERTAIN_STARTED")
        self.assertEqual(self.book.unresolved(), ((3, D1, 10),))

    def test_unresolved_survives_fresh_process_and_abandon_never_replays(self):
        self.book.claim(8, D1, 10)
        self.assertEqual(self.book.claim(3, D2, 11), "UNRESOLVED_OTHER")
        fresh = Ledger(self.git, ANCHOR)
        self.assertEqual(fresh.unresolved(), ((8, D1, 10),))
        with self.assertRaises(LedgerError):
            fresh.abandon(8, D1, recovery_run_id=10)
        with self.assertRaises(LedgerError):
            fresh.abandon(8, D2, recovery_run_id=20)
        with self.assertRaises(LedgerError):
            fresh.abandon(99, D1, recovery_run_id=20)
        self.assertEqual(fresh.abandon(8, D1, recovery_run_id=20), "FINISHED")
        terminal = fresh.read().terminal[8]
        self.assertEqual(terminal.state, "abandoned")
        self.assertEqual((terminal.run_id, terminal.recovery_run_id), (10, 20))
        self.assertEqual(fresh.unresolved(), ())
        self.assertEqual(fresh.claim(3, D2, 11), "CLAIMED")
        self.assertEqual(fresh.abandon(8, D1, recovery_run_id=20), "REPLAY_TERMINAL")
        self.assertEqual(fresh.claim(8, D1, 21), "REPLAY_TERMINAL")
        with self.assertRaises(LedgerError):
            fresh.finish(8, D1, 10, "succeeded")

    def test_competing_abandon_does_not_replace_original_outcome(self):
        self.book.claim(1, D1, 10)
        other = Ledger(self.git, ANCHOR)
        self.git.interleave = lambda: other.finish(1, D1, 10, "succeeded")
        with self.assertRaises(LedgerError):
            self.book.abandon(1, D1, recovery_run_id=20)
        self.assertEqual(self.book.read().terminal[1].state, "succeeded")
        self.assertEqual(self.book.unresolved(), ())

    def test_competing_claim_same_id_cas_rejects_loser(self):
        winner = Ledger(self.git, ANCHOR)
        self.git.interleave = lambda: self.assertEqual(winner.claim(4, D1, 20), "CLAIMED")
        with self.assertRaises(LedgerError):
            self.book.claim(4, D1, 10)
        self.assertEqual(self.book.claim(4, D1, 10), "UNCERTAIN_STARTED")
        self.assertEqual(self.book.read().started[4].run_id, 20)
        self.assertEqual(len(self.book.read().started), 1)

    def test_competing_different_request_cas_does_not_overwrite(self):
        winner = Ledger(self.git, ANCHOR)
        self.git.interleave = lambda: winner.claim(6, D1, 20)
        with self.assertRaises(LedgerError):
            self.book.claim(7, D2, 10)
        self.assertEqual(set(self.book.read().started), {6})
        self.assertEqual(self.book.claim(7, D2, 10), "UNRESOLVED_OTHER")
        winner.finish(6, D1, 20, "succeeded")
        self.assertEqual(self.book.claim(7, D2, 10), "CLAIMED")
        self.assertEqual(set(self.book.read().started), {6, 7})

    def test_lost_claim_response_never_authorizes_mutation(self):
        self.git.fail_after_advance = True
        with self.assertRaises(LedgerError):
            self.book.claim(2, D1, 10)
        # The branch write may actually have succeeded. A fresh process
        # cannot infer whether Project execution began, so never replay.
        self.assertEqual(Ledger(self.git, ANCHOR).claim(2, D1, 11), "UNCERTAIN_STARTED")

    def test_interruption_before_or_after_terminal(self):
        self.book.claim(2, D1, 10)
        self.git.fail_before_advance = True
        with self.assertRaises(LedgerError):
            self.book.finish(2, D1, 10, "succeeded")
        self.assertEqual(Ledger(self.git, ANCHOR).claim(2, D1, 11), "UNCERTAIN_STARTED")
        self.git.fail_after_advance = True
        with self.assertRaises(LedgerError):
            self.book.finish(2, D1, 10, "succeeded")
        self.assertEqual(Ledger(self.git, ANCHOR).claim(2, D1, 12), "REPLAY_TERMINAL")

    def test_missing_branch_or_anchor_never_initialized(self):
        self.git.tip = None
        with self.assertRaises(LedgerError):
            self.book.claim(1, D1, 10)
        self.assertEqual(self.git.writes, [])
        self.git.tip = ANCHOR
        # A nonempty genesis tree is not a valid manually trusted anchor.
        self.git.trees[EMPTY] = {"unrelated": "f"*40}
        with self.assertRaises(LedgerError):
            self.book.claim(1, D1, 10)
        self.assertEqual(self.git.writes, [])

    def test_modified_and_deleted_history_require_stop(self):
        self.book.claim(1, D1, 10)
        saved_head = self.git.tip
        path = fixture_record(1, D1, 10, "started").path
        self.git.raw_append(path, fixture_record(1, D2, 10, "started").encode())
        with self.assertRaises(LedgerError):
            Ledger(self.git, ANCHOR).claim(2, D1, 11)
        self.git.tip = saved_head
        tree = self.git.sha("delete")
        self.git.trees[tree] = {}
        self.git.advance(self.git.create_commit(saved_head, tree))
        with self.assertRaises(LedgerError):
            Ledger(self.git, ANCHOR).claim(2, D1, 11)

    def test_invalid_record_path_extra_field_and_forged_terminal(self):
        for path, raw in (
            ("unrelated.txt", fixture_record(1, D1, 10, "started").encode()),
            (fixture_record(1, D1, 10, "started").path, b'{"private": "raw data"}\n'),
            (fixture_record(1, D1, 10, "succeeded").path, fixture_record(1, D1, 10, "succeeded").encode()),
        ):
            with self.subTest(path=path):
                self.git.tip = ANCHOR
                self.git.raw_append(path, raw)
                before = list(self.git.writes)
                with self.assertRaises(LedgerError):
                    Ledger(self.git, ANCHOR).claim(2, D1, 11)
                self.assertEqual(self.git.writes, before)

    def test_commit_merge_or_hidden_tree_entries_rejected(self):
        self.book.claim(1, D1, 10)
        head = self.git.tip
        commit = self.git.commits[head]
        self.git.commits[head] = replace(commit, parents=(ANCHOR, ANCHOR))
        with self.assertRaises(LedgerError):
            Ledger(self.git, ANCHOR).read()
        self.git.commits[head] = commit
        self.git.trees[commit.tree]["hidden"] = "e"*40
        with self.assertRaises(LedgerError):
            Ledger(self.git, ANCHOR).read()

    def test_rollback_detected_with_in_process_prefix_or_trusted_checkpoint(self):
        self.book.claim(1, D1, 10)
        checkpoint = self.git.tip
        self.book.finish(1, D1, 10, "failed")
        self.git.tip = ANCHOR
        with self.assertRaises(LedgerError):
            self.book.read()
        with self.assertRaises(LedgerError):
            Ledger(self.git, ANCHOR, checkpoint).read()
        # A freshly started stateless reader with only genesis cannot detect
        # a force reset to an older valid prefix. Branch protection is mandatory.
        self.assertEqual(Ledger(self.git, ANCHOR).read().started, {})

    def test_invalid_record_fields_and_noncanonical_rejected(self):
        valid = fixture_record(2, D1, 10, "started")
        for raw in (valid.encode().rstrip(), valid.encode().replace(b'"schema":2', b'"schema":true'),
                    valid.encode().replace(b'"request_id":2', b'"request_id":2,"request_id":2'),
                    valid.encode().replace(b'"run_id":10', b'"run_id":0'),
                    valid.encode().replace(D1.encode(), b"invalid")):
            with self.subTest(raw=raw), self.assertRaises(LedgerError):
                Record.decode(raw)


class GitHubBoundaryTests(unittest.TestCase):
    def test_env_requires_isolation_protection_anchor_identity_and_dedicated_token(self):
        valid = {
            "PROJECT_REQUEST_LEDGER_PROTECTED": "true",
            "PROJECT_REQUEST_LEDGER_ISOLATED": "true",
            "PROJECT_REQUEST_LEDGER_TOKEN": "synthetic-ledger",
            "PROJECT_REQUEST_LEDGER_REPOSITORY_ID": "123",
            "PROJECT_REQUEST_LEDGER_ANCHOR": ANCHOR,
            "PROJECT_REQUEST_LEDGER_CHECKPOINT": EMPTY,
            "GITHUB_TOKEN": "synthetic-ingress",
        }
        for key in ("PROJECT_REQUEST_LEDGER_PROTECTED", "PROJECT_REQUEST_LEDGER_ISOLATED",
                    "PROJECT_REQUEST_LEDGER_TOKEN", "PROJECT_REQUEST_LEDGER_REPOSITORY_ID",
                    "PROJECT_REQUEST_LEDGER_ANCHOR"):
            with self.subTest(key=key), self.assertRaises(LedgerError):
                Ledger.from_env({k: v for k, v in valid.items() if k != key})
        for identity in ("0", "001", "invalid", "9"*19):
            with self.subTest(identity=identity), self.assertRaises(LedgerError):
                Ledger.from_env({**valid, "PROJECT_REQUEST_LEDGER_REPOSITORY_ID": identity})
        result = Ledger.from_env(valid)
        self.assertEqual(result.anchor, ANCHOR)
        self.assertEqual(result.checkpoint, EMPTY)
        self.assertEqual(result.api._token, "synthetic-ledger")
        self.assertEqual(result.api._repository_id, 123)

    @staticmethod
    def identity(**changes):
        return {**{"id": 123, "full_name": ledger.REPOSITORY,
                   "private": True, "visibility": "private"}, **changes}

    def test_identity_mismatch_blocks_any_git_operation(self):
        for identity in (
            self.identity(id=456), self.identity(private=False),
            self.identity(visibility="public"), self.identity(full_name="another/repo"),
        ):
            api = GitHubLedgerAPI("synthetic", 123, opener=Mock())
            with self.subTest(identity=identity), patch.object(
                    api, "_raw_call", return_value=(identity, None)) as call:
                with self.assertRaises(LedgerError):
                    api.advance(ANCHOR)
                call.assert_called_once_with("GET", "")
                call.reset_mock()
                with self.assertRaises(LedgerError):
                    api.head()
                call.assert_called_once_with("GET", "")

    def test_git_data_update_is_normal_non_force_and_no_raw_output(self):
        opener = MagicMock()
        api = GitHubLedgerAPI("synthetic-token", 123, opener=opener)
        result = opener.open.return_value.__enter__.return_value
        result.read.side_effect = [
            json.dumps(self.identity()).encode(),
            json.dumps({"ref": ledger.REF, "object": {"type": "commit", "sha": ANCHOR}}).encode(),
        ]
        result.headers = {}
        api.advance(ANCHOR)
        calls = opener.open.call_args_list
        self.assertEqual(calls[0].args[0].full_url, ledger.API_BASE)
        self.assertEqual(calls[0].args[0].get_method(), "GET")
        request = calls[1].args[0]
        self.assertEqual(request.get_method(), "PATCH")
        self.assertEqual(request.full_url, ledger.API_BASE + "/git/refs/heads/" + ledger.BRANCH)
        self.assertEqual(json.loads(request.data), {"sha": ANCHOR, "force": False})
        self.assertEqual(request.headers["Authorization"], "Bearer synthetic-token")
        self.assertEqual(ledger.API_BASE, "https://api.github.com/repos/dj-kata/project-request-ledger")
        opener.open.side_effect = urllib.error.URLError("private server text")
        with self.assertRaisesRegex(LedgerError, "^LEDGER_API_FAILED$"):
            api.advance(ANCHOR)
        self.assertEqual(opener.open.call_count, 3)

    def test_tree_rejects_truncation_symlink_or_ignored_directory(self):
        api = GitHubLedgerAPI("synthetic", 123, opener=Mock())
        for value in (
            {"sha": EMPTY, "truncated": True, "tree": []},
            {"sha": EMPTY, "truncated": False, "tree": [
                {"path": "requests/1/started.json", "mode": "120000", "type": "blob", "sha": ANCHOR}
            ]},
            {"sha": EMPTY, "truncated": False, "tree": [
                {"path": "hidden", "mode": "040000", "type": "tree", "sha": ANCHOR}
            ]},
        ):
            with self.subTest(), patch.object(api, "_call", return_value=(value, None)):
                with self.assertRaises(LedgerError):
                    api.tree(EMPTY)

    def test_commit_diff_pagination_and_nonaddition_rejected_at_history(self):
        api = GitHubLedgerAPI("synthetic", 123, opener=Mock())
        value = {"sha": ANCHOR, "commit": {"tree": {"sha": EMPTY}},
                 "parents": [{"sha": "c"*40}], "files": [{
                     "filename": "requests/1/started.json", "status": "added", "sha": "d"*40,
                 }]}
        with patch.object(api, "_call", return_value=(value, "next")):
            with self.assertRaises(LedgerError):
                api.commit(ANCHOR)

    def test_create_tree_only_canonical_public_record(self):
        api = GitHubLedgerAPI("synthetic", 123, opener=Mock())
        record = fixture_record(5, D1, 10, "started")
        with patch.object(api, "_call", return_value=({"sha": EMPTY}, None)) as call:
            self.assertEqual(api.create_tree(ANCHOR, record.path, record.encode()), EMPTY)
            payload = call.call_args.args[2]
            self.assertEqual(payload["tree"][0]["content"], record.encode().decode())
            with self.assertRaises(LedgerError):
                api.create_tree(ANCHOR, "invalid-path", record.encode())
            self.assertEqual(call.call_count, 1)


if __name__ == "__main__":
    unittest.main()
