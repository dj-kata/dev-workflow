"""Step 19 PR-A: synthetic evidence must never widen the execution boundary."""
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from tools import project_api as pa
from tools import project_request_ingress as ingress
from tools import project_request_ledger as ledger
from tools import project_result_client as client
from tools import project_result_reader as reader
from tools import projectctl as ctl
from test_project_request_witness import Pair
from test_project_result import MemoryFloor, digest
from test_projectctl import Clock, NOW, INTAKE, IID, FakeGh, request

NEW = ("dj-kata/stream_helper_core", "dj-kata/inf_daken_counter_obsw")
CFG = ingress.IngressConfig(ctl.REPO_ID, INTAKE, IID)


def evidence(c):
    with patch.object(reader, "now", return_value=NOW):
        return reader.historic_request(c, CFG, c["id"], digest(c))


class HistoryOnly(unittest.TestCase):
    def test_pre_expansion_golden_target_and_receipt_bytes(self):
        for repo, key, receipt in (
            ("dj-kata/dev-workflow",
             "459391c5c5b5ca5e218f6e8df6ae55afbc33c2f8146a3bc45d95cbf2e9ac243c",
             "661f8061c3edbeae43c31ef93683b1d6f0346b7c10fc047716c9939734f580d3"),
            ("dj-kata/sdvx_helper",
             "3ee6c4599e091a89237c46cd785b785feb141da891e778f261b4893f1732849b",
             "fc0a883d88abd2e381b63043d312ada6635103c0490cbecf5eabe9d93fb84f5d"),
        ):
            self.assertEqual(ledger.target_key(repo, "issue", 51), key)
            self.assertEqual(reader.historical_target_key(repo, "issue", 51), key)
            raw = ledger.Record(101, "a"*64, 40, "succeeded", target_key=key,
                request_created_at="2026-12-28T07:55:00.000000Z", apply=True).encode()
            self.assertEqual(hashlib.sha256(raw).hexdigest(), receipt)

    def test_four_repositories_same_number_distinct_issue_pr_history(self):
        keys = set()
        for repo in pa.HISTORY_REPOSITORIES:
            for kind in ("issue", "pr"):
                with self.subTest(repo=repo, kind=kind):
                    c = request(repository=repo, kind=kind)
                    e = evidence(c)
                    self.assertNotIsInstance(e, ingress.RequestEnvelope)
                    key = reader.historical_target_key(repo, kind, 51)
                    keys.add(key)
                    # Populate an in-memory historical fixture, not via the worker.
                    pair = Pair()
                    pair.book.claim(e.comment_id, e.digest, 40, target_key=key,
                        request_created_at=reader.timestamp(e.created_at), apply=True)
                    pair.book.finish(e.comment_id, e.digest, 40, "succeeded")
                    floor = MemoryFloor(pair)
                    before = (list(pair.l.writes), list(pair.w.writes))
                    r = reader.observe(pair.fresh(), floor, e.comment_id, e.digest, e)
                    client.validate_result(r)
                    self.assertEqual((r["identity"], r["receipt"], r["project"]),
                                     ("exact", "succeeded", "not_configured"))
                    self.assertEqual(r["binding"], reader.receipt_binding(e))
                    self.assertEqual((pair.l.writes, pair.w.writes), before)
        self.assertEqual(len(keys), 8)

    def test_history_rejects_alias_and_tampering(self):
        for repo in ("dj-kata/other", NEW[0].upper(), NEW[1]+"/"):
            with self.assertRaises(reader.ReaderError):
                evidence(request(repository=repo))
        c = request(repository=NEW[0])
        with self.assertRaises(reader.ReaderError):
            reader.historic_request(c, CFG, c["id"], "0"*64)

    def test_new_targets_not_executable_or_approvable(self):
        for repo in NEW:
            with self.assertRaises(ledger.LedgerError):
                ledger.target_key(repo, "issue", 51)
            for apply in (False, True):
                with self.assertRaises(ingress.IngressError):
                    ingress.parse_request(request(repository=repo, apply=apply), CFG, NOW)
        with tempfile.TemporaryDirectory() as td:
            gh = FakeGh(Clock())
            gh.comments = [request(101+i, repository=r) for i, r in enumerate(NEW)]
            owner = ctl.Controller(ctl.Gateway(gh), ctl.StateStore(Path(td)/"owner"),
                clock=gh.clock, ask=lambda _: "INITIALIZE", output=lambda _: None)
            self.assertEqual(owner.run("initialize"), "INITIALIZED")
            self.assertEqual(owner.run("approve"), "NO_CANDIDATE")
            self.assertEqual(gh.write_log, [])

    def test_public_target_read_pins_current_identity(self):
        for repo in NEW:
            e = evidence(request(repository=repo))
            root = "repos/" + repo
            metadata = dict(id=pa.REPOSITORY_IDS[repo], full_name=repo, private=False,
                visibility="public", owner=dict(id=ctl.OWNER_ID, login=ctl.OWNER_LOGIN))
            issue = FakeGh(Clock()).issue(51, url=ctl.API+"/"+root+"/issues/51",
                                         repository_url=ctl.API+"/"+root)
            gh = Mock()
            gh.get.side_effect = [metadata, issue]
            self.assertTrue(ctl.Gateway(gh).target_ok(e))
            for change in (dict(id=1), dict(private=True), dict(full_name=NEW[0]+"/")):
                gh.get.side_effect = [dict(metadata, **change)]
                with self.assertRaisesRegex(ctl.Stop, "REPO_MISMATCH"):
                    ctl.Gateway(gh).target_ok(e)

    def test_current_repo_identity_is_not_the_historical_receipt(self):
        from test_project_api import FakeGitHub, content
        from tools.project_update import _desired

        class TargetServer(FakeGitHub):
            def call(self, query, variables, *, mutation=False):
                result = super().call(query, variables, mutation=mutation)
                if query == pa.CONTENT_QUERY:
                    result["repository"].update(self.raw_content["repository"])
                return result

        for repo in NEW:
            e = evidence(request(repository=repo, number=7))
            key = reader.historical_target_key(repo, "issue", 7)
            pair = Pair()
            pair.book.claim(e.comment_id, e.digest, 40, target_key=key,
                request_created_at=reader.timestamp(e.created_at), apply=True)
            pair.book.finish(e.comment_id, e.digest, 40, "succeeded")
            floor = MemoryFloor(pair)
            fake = TargetServer()
            fake.registered = True
            fake.raw_content = content(repo=repo, revision=e.request.expected_revision)
            fake.raw_content["repository"]["databaseId"] = pa.REPOSITORY_IDS[repo]
            api = pa.HistoryProjectAPI(fake)
            schema = api.resolve()
            fake.values.update(reader._expected(api.config, schema, e.request))
            fake.values.update(_desired(api.config, schema, e.request, None))
            for edit, expected in (({}, "match"), ({"databaseId": 99}, "unavailable"),
                                   ({"isPrivate": True}, "unavailable")):
                fake.raw_content["repository"].update(edit)
                result = reader.observe(pair.fresh(), floor, e.comment_id, e.digest, e,
                                        project=api, pinned_project="PROJECT")
                self.assertEqual(result["receipt"], "succeeded")
                self.assertEqual(result["project"], expected)
                self.assertEqual(fake.writes, [])
