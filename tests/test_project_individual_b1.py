"""B1 end-to-end worker contracts using only synthetic HTTP and a fake book."""
from dataclasses import replace
from datetime import timedelta
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from tools import project_api as api, project_request_ingress as ingress
from tools import project_request_worker as worker, project_individual_control as ctrl
from tools.project_individual_budget import Budget, BudgetError
from test_project_api import FakeGitHub
import test_project_request_worker as fx
import test_project_request_ingress as wire
from test_step19_scope import NEW, OLD, raw


NOW = wire.NOW
ISSUED = NOW - timedelta(minutes=1)
START = NOW - timedelta(hours=2)
RUN = wire.REPO + "/actions/runs/777"
JOBS = RUN + "/attempts/1/jobs?per_page=100"
PULL = wire.REPO + "/pulls/18"
REF = wire.REPO + "/git/ref/heads/main"


def limits(bucket="core", remaining=4000, reset=3600):
    return {"X-RateLimit-Remaining": str(remaining), "X-RateLimit-Limit": "5000",
            "X-RateLimit-Reset": str(int(NOW.timestamp()) + reset), "X-RateLimit-Resource": bucket}


class Book(fx.FakeLedger):
    def __init__(self):
        super().__init__()
        self.api = SimpleNamespace()
        self.witness = SimpleNamespace(api=SimpleNamespace())

    def unresolved(self):
        for client in (self.api, self.witness.api):
            if hasattr(client, "budget_observer"):
                client.budget_observer(limits())
        return super().unresolved()

    def verify_claim(self, ident, digest, run):
        assert (digest, run) == self.records[ident]


class Project(FakeGitHub):
    def __init__(self, repo, changes):
        super().__init__()
        self.field_page_size = self.value_page_size = 100
        self.registered = True
        self.raw_content = raw(repo)
        self.raw_content["updatedAt"] = wire.STAMP
        self.values.update(category="category_theme",
                           status="status_todo" if changes == 3 else "status_in_progress",
                           action="action_review" if changes == 0 else None,
                           next_step=api.load_config().next_steps["review" if changes < 2 else "working"])
        self.headers = limits("graphql")

    def call(self, query, variables, *, mutation=False):
        if hasattr(self, "budget_observer"):
            self.budget_observer(self.headers)
        obj = super().call(query, variables, mutation=mutation)
        if "repository" in obj:
            obj["repository"].update(self.raw_content["repository"])
        return obj


class Pilot(wire.Rest):
    def __init__(self, repo=NEW[0], changes=2, apply=True):
        self.now = NOW
        self.project = Project(repo, changes)
        self.book = Book()
        self.request = wire.req_comment(repository=repo, number=7, authorization="individual",
                                        expected_status="todo" if changes == 3 else "in_progress",
                                        expected_category="theme", apply=apply,
                                        expected_next_step_code="review" if changes < 2 else "working",
                                        expected_action="review" if changes == 0 else "clear")
        self.approval = wire.approval_comment(self.request)
        self.approval.update(created_at=fx.ts(ISSUED), updated_at=fx.ts(ISSUED))
        super().__init__((self.request, self.approval))
        self.env = ingress.parse_new_request(self.request, wire.CONF, NOW)
        self.row = dict(repository_id=ctrl.NEW[repo], generation=2, phase="apply",
                        control_pr=18, previous_record_hash="c"*64)
        self.rows = {name: ctrl.initial(name) for name in NEW}
        self.rows[repo] = self.row
        self.data = dict(version=2, decision="approve", repository=repo, kind="issue",
                         apply=apply, number=7, request_id=self.env.comment_id,
                         digest=self.env.digest, record_hash=ctrl.digest(self.row),
                         blob_sha="e"*40, merge_sha=fx.SHA, base_sha="c"*40, head_sha="b"*40, main_sha=fx.SHA,
                         merged_at=fx.ts(START), not_before=fx.ts(ISSUED), issued_at=fx.ts(ISSUED),
                         expires_at=fx.ts(ISSUED+timedelta(seconds=600)),
                         **{k: self.row[k] for k in ("phase", "generation", "control_pr", "repository_id")})
        self.cfg = replace(fx.cfg(), not_before=START, apply_not_before=START,
                           individual=None, individual_v2=ctrl.GrantV2.parse(json.dumps(self.data)))
        central = dict(id=ctrl.CENTRAL_ID, full_name=ctrl.CENTRAL, private=False)
        self.values[REF] = dict(ref="refs/heads/main", url=wire.REPO+"/git/refs/heads/main",
                                object=dict(type="commit", sha=fx.SHA))
        self.values[PULL] = dict(url=PULL, number=18, merged=True, state="closed",
                                 merged_at=fx.ts(START), merge_commit_sha=fx.SHA,
                                 head=dict(repo=central, sha="b"*40), base=dict(repo=central, ref="main"),
                                 merged_by=dict(login=ctrl.OWNER, id=ctrl.OWNER_ID))
        self.values[wire.REPO + "/commits/" + fx.SHA] = dict(
            sha=fx.SHA, parents=[dict(sha="c"*40), dict(sha="b"*40)],
            files=[dict(filename="tools/project_individual_control.json", status="modified", sha="e"*40)])
        self.values[RUN] = dict(id=777, repository=central, path=".github/workflows/project-requests.yml",
                                head_branch="main", head_sha=fx.SHA, run_attempt=1, status="in_progress",
                                event="issue_comment", created_at=fx.ts(ISSUED))
        self.values[JOBS] = dict(total_count=1, jobs=[dict(name="process", id=1234, run_id=777, run_attempt=1,
                                  head_sha=fx.SHA, status="in_progress", started_at=fx.ts(ISSUED))])
        self.headers = limits()
        self.hook = None

    def open(self, req, timeout):
        if self.hook:
            self.hook(req.full_url)
        response = super().open(req, timeout)
        response.headers = self.headers
        return response

    def run(self, **kw):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/"control.json"
            path.write_bytes(ctrl.canonical(dict(version=1, repositories=self.rows)))
            with patch.object(ctrl, "CONTROL_PATH", path), patch.object(ctrl.GrantV2, "verify_checkout"):
                return worker.process(self.client(), self.book, lambda: api.ProjectAPI(self.project),
                                      self.cfg, clock=lambda: self.now, **kw)

    def control_calls(self):
        return [url for _, url in self.calls if url in (RUN, JOBS, PULL)]


class B1(unittest.TestCase):
    def test_existing_and_new_ingress_are_disjoint(self):
        for repo in NEW:
            pilot = Pilot(repo)
            with self.assertRaises(ingress.IngressError):
                ingress.parse_request(pilot.request, wire.CONF, NOW)
            for auth in ({}, {"authorization": "standing"}):
                with self.assertRaises(ingress.IngressError):
                    ingress.parse_new_request(wire.req_comment(repository=repo, **auth), wire.CONF, NOW)
        for repo in OLD:
            with self.assertRaises(ingress.IngressError):
                ingress.parse_new_request(wire.req_comment(repository=repo, authorization="individual"),
                                          wire.CONF, NOW)

    def test_complete_worker_and_field_counts(self):
        for repo in NEW:
            for changes in range(4):
                for apply in (False, True):
                    with self.subTest(repo=repo, changes=changes, apply=apply):
                        p = Pilot(repo, changes, apply)
                        self.assertTrue(p.run(), (p.calls, p.book.events, p.project.calls))
                        self.assertEqual(len(p.project.writes), changes if apply else 0)
                        self.assertEqual(p.book.terminal, {101: "succeeded" if apply else "previewed"})
                        self.assertEqual(p.control_calls().count(RUN), 1)
                        self.assertEqual(p.control_calls().count(JOBS), 1)

    def test_new_grant_no_cross_binding(self):
        p = Pilot()
        for key, other in dict(repository=NEW[1], kind="pr", number=8, apply=False).items():
            q = replace(p.env, request=replace(p.env.request, **{key: other}))
            self.assertFalse(p.cfg.individual_v2.allows(q, ingress.parse_approval(p.approval, wire.CONF, NOW), NOW))
        p.comments(wire.req_comment(repository=OLD[0]), p.approval)
        self.assertTrue(p.run())
        self.assertEqual((p.control_calls(), p.book.events), ([], []))

    def test_new_unapproved_or_terminal_no_control_reads(self):
        for terminal in (True, False):
            p = Pilot()
            if terminal:
                p.book.records[101] = (p.env.digest, 15)
                p.book.terminal[101] = "succeeded"
            else:
                p.comments(p.request)
            self.assertTrue(p.run())
            self.assertEqual((p.control_calls(), p.project.calls, p.book.events), ([], [], []))

    def test_disabled_grant_cannot_claim(self):
        p = Pilot()
        p.rows[NEW[0]] = ctrl.initial(NEW[0])
        self.assertFalse(p.run())
        self.assertEqual((p.book.events, p.project.writes), ([], []))

    def test_replay_attempt_main_and_boundary(self):
        for key, value in (("run_attempt", 2), ("run_attempt", True), ("head_sha", "8"*40),
                           ("created_at", fx.ts(START)), ("created_at", fx.ts(START-timedelta(seconds=1))),
                           ("status", "waiting"), ("status", "queued"), ("status", "pending")):
            with self.subTest(key=key, value=value):
                p = Pilot()
                p.values[RUN][key] = value
                self.assertFalse(p.run())
                self.assertFalse(p.book.events)

    def test_stale_job_or_incomplete_page(self):
        for mod in (dict(run_id=776), dict(run_attempt=2), dict(head_sha="1"*40),
                    dict(status="waiting"), dict(started_at=fx.ts(START))):
            p = Pilot()
            p.values[JOBS]["jobs"][0].update(mod)
            self.assertFalse(p.run())
            self.assertFalse(p.book.events)
        p = Pilot()
        p.values[JOBS]["total_count"] = 2
        self.assertFalse(p.run())
        self.assertFalse(p.book.events)

    def test_approval_removed_or_duplicated(self):
        for missing in (False, True):
            p = Pilot()
            if missing:
                p.comments(p.request)
            else:
                p.comments(p.request, p.approval, wire.approval_comment(p.request, ident=103))
            self.assertTrue(p.run())
            self.assertFalse(p.control_calls())
            self.assertFalse(p.book.events)

    def test_bad_quotas_do_not_claim(self):
        for bad in ({}, limits(remaining=4), limits(reset=2), limits("graphql")):
            p = Pilot()
            p.headers = bad
            self.assertFalse(p.run())
            self.assertFalse(p.book.events)

    def test_missing_registration_never_add(self):
        p = Pilot()
        p.project.registered = False
        self.assertFalse(p.run())
        self.assertFalse(p.project.writes)

    def test_wrong_identity_cannot_claim(self):
        p = Pilot()
        p.project.raw_content["repository"]["databaseId"] = ctrl.NEW[NEW[1]]
        self.assertFalse(p.run())
        self.assertFalse(p.book.events)

    def test_uncertain_write_holds_and_never_retries(self):
        for k in (1, 2, 3):
            p = Pilot(changes=3)
            p.project.fail_write_number = k
            p.project.fail_after_write = True
            with self.assertRaises(worker.Rejected):
                p.run()
            self.assertEqual(len(p.project.writes), k)
            self.assertTrue(p.book.unresolved())

    def test_terminal_failure_does_not_reclaim(self):
        p = Pilot()
        p.book.fail_finish = True
        with self.assertRaises(RuntimeError):
            p.run()
        self.assertTrue(p.book.unresolved())
        self.assertEqual(p.book.events.count(("claim", 101)), 1)

    def test_partial_state_readback_budget_loss_blocks_next_write(self):
        p = Pilot()
        p.project.mutate_hook = lambda *args: setattr(p.project, "headers", {})
        with self.assertRaises(worker.Rejected):
            p.run()
        self.assertEqual(len(p.project.writes), 1)
        self.assertTrue(p.book.unresolved())

    def test_v1_does_not_see_new_candidates(self):
        p = Pilot()
        p.cfg = replace(p.cfg, individual_v2=None,
                        individual=worker.IndividualPolicy(START, NOW+timedelta(minutes=5),
                                                           ((101, (p.env.digest, "approve")),)))
        self.assertTrue(p.run())
        self.assertEqual((p.book.events, p.project.calls, p.control_calls()), ([], [], []))

    def test_expired_v2_old_standing_and_target_errors_are_isolated(self):
        for error in ("expired", "control", "identity"):
            with self.subTest(error=error):
                p = Pilot()
                old = wire.req_comment(ident=121, authorization="standing", repository=OLD[1])
                policy = worker.StandingPolicy(START, NOW+timedelta(hours=1),
                    (((OLD[1], 61, "issue"), frozenset({"review"})),))
                p.cfg = replace(p.cfg, standing=policy)
                p.comments(p.request, p.approval, old,
                           wire.req_comment(ident=130, repository=NEW[1], authorization="individual"),
                           wire.req_comment(ident=131, repository=OLD[0], authorization="individual"))
                if error == "expired":
                    p.now = p.cfg.individual_v2.expires_at
                if error == "control":
                    p.values[PULL]["merged"] = False
                if error == "identity":
                    p.project.raw_content["repository"]["databaseId"] = 999
                result = p.run(executor=lambda *args: fx.Result("UPDATED", 1),
                               revision_guard=lambda _, req, when: req)
                self.assertEqual(result, error == "expired")
                self.assertEqual(p.book.terminal, {121: "succeeded"})
                self.assertNotIn(101, p.book.records)
                if error == "expired":
                    self.assertEqual(p.control_calls(), [])

    def test_expiry_before_claim_and_each_mutation(self):
        for position in (0, 1, 2, 3):
            with self.subTest(position=position):
                p = Pilot(changes=3)
                def expire(url):
                    # First PR read is immediately before claim. Each actual
                    # update must independently inspect the live control.
                    if url == PULL and (position == 0 or (
                            len(p.project.writes) == position-1 and p.book.records
                            and p.control_calls().count(PULL) >= 2)):
                        p.now = p.cfg.individual_v2.expires_at
                p.hook = expire
                if position:
                    with self.assertRaises(worker.Rejected):
                        p.run()
                    self.assertTrue(p.book.unresolved())
                else:
                    self.assertFalse(p.run())
                    self.assertEqual(p.book.events, [])
                self.assertEqual(len(p.project.writes), max(position-1, 0))

    def test_unknown_control_after_sent_field_is_never_success(self):
        p = Pilot(changes=1)
        p.project.mutate_hook = lambda *_: p.values[PULL].update(merged=False)
        with self.assertRaises(worker.Rejected):
            p.run()
        self.assertEqual(len(p.project.writes), 1)
        self.assertTrue(p.book.unresolved())

    def test_credential_isolation_and_fresh_pages(self):
        for pages in (1, 2, 21):
            p = Pilot()
            if pages > 1:
                rows = [wire.comment(ident, "unrelated") for ident in range(204, 204+(pages-1)*100)]
                rows.extend((p.request, p.approval))
                p.values[wire.ISSUE]["comments"] = len(rows)
                for i in range(pages):
                    p.values[f"{wire.ISSUE}/comments?per_page=100&page={i+1}"] = rows[i*100:i*100+100]
            p.project.field_page_size = p.project.value_page_size = 2
            self.assertTrue(p.run())
            self.assertEqual(sum("comments?per_page" in url for method, url in p.calls), 3*pages)
            self.assertTrue(all(url.startswith(wire.REPO+"/") or url == wire.REPO for _, url in p.calls))
            self.assertEqual(len(p.project.writes), 2)

    def test_grant_fields_cannot_fall_back(self):
        p = Pilot()
        for field, bad in (("version", 1), ("decision", "abandon"), ("apply", 1),
                           ("number", True), ("generation", 0), ("phase", "disabled"),
                           ("phase", "dry-run"), ("repository", OLD[0]), ("repository_id", True),
                           ("issued_at", "invalid"), ("expires_at", fx.ts(ISSUED+timedelta(seconds=601))),
                           ("approvals", []), ("extra", 1), ("control_pr", None)):
            with self.subTest(field=field, bad=bad), self.assertRaises(ctrl.ControlError):
                ctrl.GrantV2.parse(json.dumps({**p.data, field: bad}))

    def test_adapter_cannot_add_or_touch_other_target(self):
        p = Pilot()
        client = api.IndividualProjectAPI(p.project, p.env.request, lambda: None)
        for method, args in ((client.items, (None,)), (client.add, (None, None)),
                             (client._mutate, (api.ADD_QUERY, {}, "", "")),
                             (client.content, (NEW[0], 8, "issue")),
                             (client.content, (NEW[1], 7, "issue"))):
            with self.assertRaises(api.ProjectError):
                method(*args)
        self.assertEqual(p.project.calls, [])


    def test_final_quota_loss_requires_hold(self):
        for headers in ({}, limits("graphql", remaining=1)):
            p = Pilot(changes=1)
            p.project.mutate_hook = lambda *_: setattr(p.project, "headers", headers)
            with self.assertRaises(worker.Rejected):
                p.run()
            self.assertEqual(len(p.project.writes), 1)
            self.assertTrue(p.book.unresolved())

    def test_limited_graphql_precheck_no_retry(self):
        for code in (403, 429):
            p = Pilot()
            opener, sleep = Mock(), Mock()
            opener.open.side_effect = HTTPError(api.API_URL, code, "limited",
                                                  {"Retry-After": "1"}, None)
            p.project = api.GraphQLClient("synthetic", opener=opener, sleep=sleep)
            self.assertFalse(p.run())
            opener.open.assert_called_once()
            sleep.assert_not_called()
            self.assertFalse(p.book.events)

    def test_started_v2_requires_distinct_v1_exact_abandon(self):
        p = Pilot()
        p.book.records[101] = (p.env.digest, 42)
        # Even a separate candidate must not run in the recovery wake.
        source = fx.FakeIngress([fx.envelope(102)])
        source.recovery = (ingress.Recovery(999, 101, p.env.digest, ISSUED),)
        factory = Mock()
        def wake(config):
            return worker.process(source, p.book, factory, config, clock=lambda: NOW)
        with self.assertRaises(worker.Rejected):
            wake(p.cfg)
        for decision, digest in (("approve", p.env.digest), ("abandon", "a"*64)):
            invalid = worker.IndividualPolicy(START, NOW+timedelta(minutes=5),
                                               ((101, (digest, decision)),))
            with self.assertRaises(worker.Rejected):
                wake(replace(p.cfg, individual_v2=None, individual=invalid))
        exact = worker.IndividualPolicy(START, NOW+timedelta(minutes=5),
                                        ((101, (p.env.digest, "abandon")), (102, (fx.D, "approve"))))
        config = replace(p.cfg, individual_v2=None, individual=exact)
        source.completed = False
        with self.assertRaises(worker.Rejected):
            wake(config)
        self.assertFalse(p.book.events)
        source.completed_run_before = lambda run, created: run == 42 and created == ISSUED
        self.assertTrue(wake(config))
        self.assertEqual(p.book.events, [("abandon", 101)])
        self.assertEqual(p.book.terminal, {101: "abandoned"})
        factory.assert_not_called()


class BudgetTests(unittest.TestCase):
    def setUp(self):
        self.now, self.tick = NOW, 1
        self.b = Budget(lambda: self.now, lambda: self.tick)
        self.b.set_job(NOW, 1)
        self.deadline = NOW+timedelta(minutes=8)
        for name, bucket in Budget.EXPECTED.items():
            self.b.observer(name)(limits(bucket))
        self.b.check(self.deadline, claiming=True)

    def test_clock_jump(self):
        self.now += timedelta(seconds=30)
        with self.assertRaises(BudgetError):
            self.b.check(self.deadline)

    def test_monotonic_rollback(self):
        self.tick = 0
        with self.assertRaises(BudgetError):
            self.b.check(self.deadline)

    def test_reset_cannot_refresh_stale_quota(self):
        self.b.observer("automatic")(limits(reset=180))
        with self.assertRaises(BudgetError):
            self.b.check(self.deadline)

    def test_toctou_reserve_separates_terminal_and_new_claim(self):
        self.b.observer("ledger")(limits(remaining=210))
        with self.assertRaises(BudgetError):
            self.b.check(self.deadline, claiming=True)
        self.b.check(self.deadline)

    def test_retry_after_is_not_overridden(self):
        self.b.observer("project")({**limits("graphql"), "Retry-After": "30"})
        self.b.observer("project")(limits("graphql"))
        with self.assertRaises(BudgetError):
            self.b.check(self.deadline)
