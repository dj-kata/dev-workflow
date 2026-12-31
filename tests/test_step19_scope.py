"""Execution stays pinned even when the same item number exists in four repos."""
import json
import unittest
from unittest.mock import Mock, patch

from tools import project_api as api, project_request_worker as worker
from tools import project_workflow as workflow, project_reconcile as reconcile
from tools.project_update import Request, execute
from test_project_api import FakeGitHub, content, repository_info
import test_project_request_worker as fixtures
import test_project_workflow as dispatch

OLD = ("dj-kata/dev-workflow", "dj-kata/sdvx_helper")
NEW = ("dj-kata/stream_helper_core", "dj-kata/inf_daken_counter_obsw")


def raw(repo, parent=None, kind="issue"):
    child = content(kind, repo=repo)
    child["repository"]["databaseId"] = api.REPOSITORY_IDS.get(repo, 99)
    if parent:
        child["parent"] = {"id": "P", "repository": repository_info(parent)}
        child["parent"]["repository"]["databaseId"] = api.REPOSITORY_IDS.get(parent, 99)
    return child


class Scope(unittest.TestCase):
    def test_registry_not_an_execution_config(self):
        self.assertEqual(api.load_config().repositories, OLD)
        self.assertEqual(set(api.HISTORY_REPOSITORIES), set(OLD + NEW))
        self.assertEqual(workflow.ALLOWED_REPOS, set(OLD))
        conf = json.loads(api.CONFIG_PATH.read_text(encoding="utf8"))
        conf["repositories"].extend(NEW)
        with patch.object(api, "CONFIG_PATH") as path:
            path.read_text.return_value = json.dumps(conf)
            with self.assertRaises(api.ProjectError):
                api.load_config()

    def test_parent_projection_and_read_only_scope(self):
        for child in OLD + NEW + ("unknown/x",):
            for parent in OLD + NEW + ("unknown/x",):
                with self.subTest(child=child, parent=parent):
                    fake = FakeGitHub()
                    data = raw(child, parent)
                    for mode, scope in ((api.ProjectAPI, OLD), (api.HistoryProjectAPI, OLD + NEW)):
                        result = mode(fake)._content(data)
                        if child not in scope:
                            self.assertIsNone(result)
                            continue
                        self.assertTrue(result.has_parent)
                        self.assertEqual(result.parent_content_id, "P" if parent in OLD else None)
                        self.assertFalse(result.complete)
                    self.assertEqual(fake.writes, [])

    def test_parent_missing_private_unreadable_summary_only(self):
        for mode in (api.ProjectAPI, api.HistoryProjectAPI):
            fake = FakeGitHub()
            reader = mode(fake)
            data = raw(OLD[1], OLD[0])
            data["parent"]["repository"]["isPrivate"] = True
            self.assertIsNone(reader._content(data).parent_content_id)
            data["repository"]["isPrivate"] = True
            self.assertIsNone(reader._content(data))
            data = raw(OLD[1])
            data["subIssuesSummary"] = {"total": 2, "completed": 2}
            self.assertFalse(reader._content(data).complete)
            del data["parent"]
            with self.assertRaises(api.ProjectError):
                reader._content(data)
            for change in ({"owner": None}, {"databaseId": 999}, {"visibility":"INTERNAL"}):
                data = raw(OLD[1], OLD[0])
                data["parent"]["repository"].update(change)
                with self.assertRaises(api.ProjectError):
                    reader._content(data)
            fake.content_hook = Mock(side_effect=api.ProjectError("API_UNAVAILABLE"))
            with self.assertRaises(api.ProjectError):
                reader.content(OLD[1], 7, "issue")
            self.assertEqual(fake.writes, [])

    def test_history_type_identity_and_no_mutations(self):
        for repo in OLD + NEW:
            for kind in ("issue", "pr"):
                data = raw(repo, kind=kind)
                rep = data["repository"]
                client = Mock()
                client.call.return_value = {"repository":dict(rep, issueOrPullRequest=data)}
                reader = api.HistoryProjectAPI(client)
                obj = reader.content(repo, 7, kind)
                self.assertEqual((obj.repository, obj.kind), (repo, kind))
                for f in (reader.add, reader.write_field, reader.items, reader._mutate):
                    with self.assertRaises(api.ProjectError):
                        f(None, None)
                self.assertEqual(client.call.call_count, 1)
                for change in ({"databaseId": 0}, {"databaseId": float(rep["databaseId"])},
                               {"isPrivate": True}, {"visibility":"PRIVATE"},
                               {"owner":{"login":"other"}}, {"nameWithOwner":repo.upper()}):
                    client.call.return_value = {"repository":dict(rep, **change, issueOrPullRequest=data)}
                    with self.assertRaises(api.ProjectError):
                        reader.content(repo, 7, kind)

    def test_direct_dispatch_scan_repair_ineligible(self):
        form = dispatch.ProjectWorkflowTests()
        form.setUp()
        for repo in NEW:
            for kind in ("pr", "issue"):
                for apply in (False, True):
                    fake = FakeGitHub()
                    fake.registered = True
                    fake.raw_content = raw(repo, kind=kind)
                    target = api.ProjectAPI(fake)
                    with self.assertRaisesRegex(api.ProjectError, "TARGET_NOT_ALLOWED"):
                        execute(target, Request(repo, 7, kind, "working", apply=apply))
                    self.assertEqual(fake.calls, [])
                    with self.assertRaises(workflow.Rejected):
                        workflow.build_command("update", form.env, form.event(dict(
                            form.inputs, repository=repo, kind=kind, apply=str(apply).lower())))
                    update = Mock()
                    reconcile.reconcile(target, apply=apply, update=update)
                    update.assert_not_called()
                    self.assertEqual(fake.writes, [])

    def test_even_injected_approved_candidate_never_claims_or_prepares(self):
        for repo in NEW:
            for apply in (False, True):
                for mode in ("individual", "standing"):
                    e = fixtures.envelope(repository=repo, apply=apply, mode=mode)
                    ledger, factory, executor = Mock(), Mock(), Mock()
                    ledger.unresolved.return_value = ()
                    policy = Mock()
                    policy.allows.return_value = True
                    with self.assertRaises(worker.Rejected):
                        worker.process(fixtures.FakeIngress([e]), ledger, factory,
                            fixtures.cfg(policy=policy), clock=lambda: fixtures.NOW, executor=executor)
                    for op in (ledger.claim, ledger.prepare, ledger.witness.prepare,
                               ledger.replay_status, factory, executor):
                        op.assert_not_called()
