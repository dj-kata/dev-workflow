"""P9 orchestration with synthetic ingress, ledger, and Project executor."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import tempfile
from pathlib import Path
import unittest

from tools import project_request_worker as w
from tools.project_request_ingress import RequestEnvelope, Approval, Recovery, IngressError
from tools.project_update import Request, Result
from tools.project_api import ProjectError

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
START = NOW - timedelta(hours=1)
SHA = "a"*40
D = "b"*64


def ts(date):
    return date.strftime("%Y-%m-%dT%H:%M:%SZ")


def envelope(ident=101, *, apply=True, mode="individual", **kwargs):
    request = Request("dj-kata/sdvx_helper", 76, "issue", "review",
                      expected_revision=ts(START), expected_status="in_progress",
                      expected_action="clear", expected_next_step_code="working",
                      expected_category="task", next_step_code="review", apply=apply)
    return RequestEnvelope(ident, D, START + timedelta(minutes=1),
                           replace(request, **kwargs), "dot", mode)


def approval(env):
    return Approval(900 + env.comment_id, env.comment_id, env.digest, NOW - timedelta(minutes=2))


def cfg(*, apply=True, policy=None, decision="approve"):
    individual = w.IndividualPolicy(START, NOW + timedelta(minutes=5),
                                    tuple((n, (D, decision)) for n in range(100, 106)))
    return w.Settings(777, 100, 200, SHA, START, START if apply else None, policy, individual)


class FakeIngress:
    def __init__(self, envelopes=(), *, approved=True):
        self.envelopes = tuple(envelopes)
        self.approved = approved
        self.validations = 0
        self.recovery = ()
        self.fail_after = None
        self.completed = True
        self.head_ok = True

    def check_main_head(self, sha):
        if not self.head_ok or sha != SHA:
            raise IngressError("stale main")

    def approved_requests(self):
        return tuple((e, approval(e)) for e in self.envelopes
                     if self.approved and e.authorization == "individual")

    def valid_requests(self):
        return self.envelopes

    def revalidate_request(self, env):
        self.validations += 1
        if self.fail_after is not None and self.validations >= self.fail_after:
            raise IngressError("private test")
        if env not in self.envelopes:
            raise IngressError("missing")
        return env.request

    def revalidate(self, env, owner):
        if (env, owner) not in self.approved_requests():
            raise IngressError("approval changed")
        return self.revalidate_request(env)

    def recovery_requests(self):
        return self.recovery

    def revalidate_recovery(self, item):
        if item not in self.recovery:
            raise IngressError("deleted")
        return item

    def completed_run_before(self, run, created):
        return self.completed and run == 42 and created < NOW


class FakeLedger:
    # This survives constructing a new ingress/worker (fresh process model).
    def __init__(self):
        self.records = {}
        self.terminal = {}
        self.events = []
        self.claim_outcome = None
        self.fail_finish = False

    def unresolved(self):
        return tuple((ident, digest, run) for ident, (digest, run) in self.records.items()
                     if ident not in self.terminal)

    def replay_status(self, ident, digest, **metadata):
        if ident not in self.records:
            return "UNKNOWN"
        if self.records[ident][0] != digest:
            return "DIGEST_CONFLICT"
        return "REPLAY_TERMINAL" if ident in self.terminal else "UNCERTAIN_STARTED"

    def claim(self, ident, digest, run, *, target_key, request_created_at, apply):
        assert len(target_key) == 64 and request_created_at.endswith("Z") and type(apply) is bool
        self.events.append(("claim", ident))
        if self.claim_outcome:
            return self.claim_outcome
        if ident in self.records:
            return "REPLAY_TERMINAL" if ident in self.terminal else "UNCERTAIN_STARTED"
        if self.unresolved():
            return "UNRESOLVED_OTHER"
        self.records[ident] = (digest, run)
        return "CLAIMED"

    def finish(self, ident, digest, run, state):
        self.events.append(("finish", state))
        if self.fail_finish:
            raise RuntimeError("PRIVATE DATA")
        assert self.records[ident] == (digest, run)
        self.terminal[ident] = state
        return "FINISHED"

    def abandon(self, ident, digest, *, recovery_run_id):
        assert self.records[ident][0] == digest
        self.events.append(("abandon", ident))
        self.terminal[ident] = "abandoned"
        return "FINISHED"


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.writes = []
        self.book = FakeLedger()

    def run_scan(self, ingress, config=None, executor=None):
        return w.process(ingress, self.book, lambda: object(),
                         config or cfg(), clock=lambda: NOW,
                         executor=executor or self.execute,
                         revision_guard=lambda api, request, created_at: request)

    def execute(self, api, request):
        self.assertTrue(self.book.unresolved(), "receipt must precede Project access")
        self.writes.append(request)
        return Result("UPDATED" if request.apply else "DRY_RUN_CHANGE", int(request.apply))

    def test_individual_requires_separate_approval_and_preview_distinct(self):
        request = envelope(apply=False)
        self.assertTrue(self.run_scan(FakeIngress([request], approved=False)))
        self.assertEqual(self.writes, [])
        self.assertTrue(self.run_scan(FakeIngress([request]), cfg(apply=False)))
        self.assertEqual(self.book.terminal, {101: "previewed"})
        self.assertEqual(len(self.writes), 1)
        self.assertFalse(self.writes[0].apply)
        self.assertTrue(self.run_scan(FakeIngress([request])))
        self.assertEqual(len(self.writes), 1)

    def test_apply_optin_and_cutoff(self):
        request = envelope()
        self.assertTrue(self.run_scan(FakeIngress([request]), cfg(apply=False)))
        self.assertTrue(self.run_scan(FakeIngress([request]), replace(cfg(), apply_not_before=NOW)))
        self.assertFalse(self.book.records)
        self.assertEqual(self.writes, [])
        self.assertTrue(self.run_scan(FakeIngress([request])))
        self.assertEqual(self.book.terminal, {101: "succeeded"})

    def test_modified_or_deleted_between_claim_and_execution(self):
        ingress = FakeIngress([envelope()])
        ingress.fail_after = 2
        self.assertFalse(self.run_scan(ingress))
        self.assertEqual(self.writes, [])
        self.assertEqual(self.book.terminal, {101: "failed"})

    def test_duplicate_or_competitor_never_mutates(self):
        for result in ("DIGEST_CONFLICT", "UNCERTAIN_STARTED", "UNRESOLVED_OTHER"):
            with self.subTest(result=result):
                self.book.claim_outcome = result
                with self.assertRaises(w.Rejected):
                    self.run_scan(FakeIngress([envelope()]))
        self.assertEqual(self.writes, [])

    def test_uncertain_mutation_blocks_all_future_items_even_deleted_request(self):
        first = FakeIngress([envelope()])
        def partial(*_):
            raise ProjectError("partial", 5)
        with self.assertRaises(w.Rejected):
            self.run_scan(first, executor=partial)
        self.assertEqual(self.book.unresolved(), ((101, D, 777),))
        # First comment deleted; a second unrelated request cannot bypass it.
        with self.assertRaises(w.Rejected):
            self.run_scan(FakeIngress([envelope(102)]))
        self.assertFalse(self.writes)

    def test_failed_before_mutation_terminal_and_independent_request_continues(self):
        first = FakeIngress([envelope(101), envelope(102)])
        def stale(*args):
            if not self.book.terminal:
                raise ProjectError("stale", 4)
            return self.execute(*args)
        self.assertFalse(self.run_scan(first, executor=stale))
        self.assertEqual(self.book.terminal, {101: "failed", 102: "succeeded"})

    def test_failed_ack_is_uncertain_and_cannot_repeat(self):
        self.book.fail_finish = True
        with self.assertRaises(RuntimeError):
            self.run_scan(FakeIngress([envelope()]))
        self.assertEqual(len(self.writes), 1)
        self.assertTrue(self.book.unresolved())
        self.book.fail_finish = False
        with self.assertRaises(w.Rejected):
            self.run_scan(FakeIngress([envelope()]))
        self.assertEqual(len(self.writes), 1)

    def test_owner_recovery_requires_completed_original_run_and_distinct_scan(self):
        self.book.records[101] = (D, 42)
        ingress = FakeIngress([envelope(102)])
        ingress.recovery = (Recovery(999, 101, D, NOW - timedelta(minutes=1)),)
        ingress.completed = False
        recovery_cfg = cfg(decision="abandon")
        with self.assertRaises(w.Rejected):
            self.run_scan(ingress, recovery_cfg)
        self.assertTrue(self.book.unresolved())
        ingress.completed = True
        with self.assertRaises(w.Rejected):
            self.run_scan(ingress, cfg())  # approval alone cannot authorize abandonment
        self.assertTrue(self.run_scan(ingress, recovery_cfg))
        self.assertEqual(self.book.terminal, {101: "abandoned"})
        self.assertEqual(self.writes, [])
        self.assertTrue(self.run_scan(ingress))
        self.assertEqual(self.book.terminal, {101: "abandoned", 102: "succeeded"})

    def test_wrong_digest_recovery_keeps_orphan(self):
        self.book.records[101] = (D, 42)
        ingress = FakeIngress([])
        ingress.recovery = (Recovery(999, 101, "c"*64, NOW - timedelta(minutes=1)),)
        with self.assertRaises(w.Rejected):
            self.run_scan(ingress)
        self.assertTrue(self.book.unresolved())

    def test_individual_comment_is_not_authority_without_private_digest_grant(self):
        ingress = FakeIngress([envelope()])
        self.assertTrue(self.run_scan(ingress, replace(cfg(), individual=None)))
        self.assertFalse(self.book.records)
        base = {"version": 1, "not_before": ts(START),
                "expires_at": ts(NOW + timedelta(minutes=1)),
                "approvals": [{"request_id": 101, "digest": "c"*64, "decision": "approve"}]}
        wrong = w.IndividualPolicy.parse(json.dumps(base))
        self.assertTrue(self.run_scan(ingress, replace(cfg(), individual=wrong)))
        self.assertFalse(self.book.records)
        good = w.IndividualPolicy.parse(json.dumps(base | {"approvals": [
            {"request_id": 101, "digest": D, "decision": "approve"}]}))
        self.assertTrue(self.run_scan(ingress, replace(cfg(), individual=good)))
        self.assertEqual(self.book.terminal[101], "succeeded")
        self.assertFalse(good.allows(approval(envelope()), "abandon", NOW))
        self.assertFalse(good.allows(approval(envelope()), "approve", NOW + timedelta(hours=1)))
        with self.assertRaises(w.Rejected):
            w.IndividualPolicy.parse(json.dumps(base | {"approvals": base["approvals"] * 2}))

    def test_policy_exact_scope_and_expiry_no_fallback_for_individual(self):
        data = {"version": 1, "not_before": ts(START), "expires_at": ts(NOW + timedelta(days=1)),
                "items": [{"repository": "dj-kata/sdvx_helper", "number": 76,
                           "kind": "issue", "events": ["review", "complete"]}]}
        policy = w.StandingPolicy.parse(json.dumps(data))
        individual = envelope(100)
        good = envelope(101, mode="standing")
        wrong = envelope(102, mode="standing", number=77)
        unresolved = envelope(103, mode="standing", expected_action="verification",
                              resolved_action="verification")
        old = replace(envelope(104, mode="standing"), created_at=START - timedelta(seconds=1))
        completed_with_action = envelope(105, mode="standing", event="complete",
                                        expected_action="review", resolved_action="review",
                                        next_step_code="clear")
        self.assertTrue(self.run_scan(FakeIngress([individual, good, wrong, unresolved, old,
                                                  completed_with_action], approved=False),
                                      cfg(policy=policy)))
        self.assertEqual(list(self.book.terminal), [101])
        self.assertFalse(policy.allows(good, NOW + timedelta(days=2)))
        # Non-policy or expired policy cannot authorize an individual request.
        self.assertFalse(policy.allows(individual, NOW))

    def test_policy_invalid_schema_duplicate_scope_and_expiry(self):
        base = {"version": 1, "not_before": ts(START), "expires_at": ts(NOW + timedelta(days=1)),
                "items": [{"repository": "dj-kata/sdvx_helper", "number": 76,
                           "kind": "issue", "events": ["working"]}]}
        for data in (base | {"version": True},
                     base | {"expires_at": ts(NOW + timedelta(days=31))},
                     base | {"items": base["items"] * 2},
                     base | {"items": [base["items"][0] | {"events": ["candidate"]}]},
                     base | {"items": [base["items"][0] | {"repository": "private/repo"}]}):
            with self.subTest(data=data), self.assertRaises(w.Rejected):
                w.StandingPolicy.parse(json.dumps(data))

    def test_bounded_fresh_attempts_leave_unclaimed_for_next_wake(self):
        self.book.records[100] = (D, 42)
        self.book.terminal[100] = "previewed"
        ingress = FakeIngress([envelope(i) for i in range(100, 106)])
        self.assertTrue(self.run_scan(ingress))
        self.assertEqual([r.number for r in self.writes], [76,76,76])
        self.assertEqual(set(self.book.terminal), {100,101,102,103})
        self.assertNotIn(104, self.book.records)
        self.assertNotIn(105, self.book.records)
        # Full enumeration and terminal replay skips do not consume budget.
        self.assertTrue(self.run_scan(ingress))
        self.assertEqual(len(self.writes), 5)
        self.assertEqual(set(self.book.terminal), set(range(100,106)))

    def test_cached_terminal_digest_conflict_stops_before_revalidation(self):
        self.book.records[101] = ("c"*64, 42)
        self.book.terminal[101] = "succeeded"
        ingress = FakeIngress([envelope()])
        with self.assertRaises(w.Rejected):
            self.run_scan(ingress)
        self.assertEqual(ingress.validations, 0)
        self.assertEqual(self.writes, [])

    def test_stale_main_blocks_before_any_ledger_claim(self):
        ingress = FakeIngress([envelope()])
        ingress.head_ok = False
        with self.assertRaises(IngressError):
            self.run_scan(ingress)
        self.assertEqual(self.book.events, [])


class ContextTests(unittest.TestCase):
    def setUp(self):
        self.env = {
            "GITHUB_REPOSITORY": w.REPO, "GITHUB_REPOSITORY_ID": str(w.REPO_ID),
            "GITHUB_REF": "refs/heads/main", "GITHUB_ACTOR": w.OWNER,
            "GITHUB_ACTOR_ID": str(w.OWNER_ID), "GITHUB_TRIGGERING_ACTOR": w.OWNER,
            "GITHUB_RUN_ATTEMPT": "1", "GITHUB_SHA": SHA, "GITHUB_RUN_ID": "777",
            "GITHUB_WORKFLOW_REF": w.REPO + "/.github/workflows/project-requests.yml@refs/heads/main",
            "GITHUB_EVENT_NAME": "issue_comment", "PROJECT_AUTOMATION_ENABLED": "true",
            "PROJECT_REQUESTS_ENABLED": "true", "PROJECT_REQUESTS_ENV_READY": "true",
            "PROJECT_REQUESTS_APPROVAL_READY": "true",
            "PROJECT_REQUEST_ISSUE_NUMBER": "100", "PROJECT_REQUEST_ISSUE_ID": "200",
            "PROJECT_REQUESTS_NOT_BEFORE": ts(START),
        }
        owner = {"id": w.OWNER_ID, "login": w.OWNER}
        self.event = {"repository": {"id": w.REPO_ID, "full_name": w.REPO, "private": False},
                      "action": "created", "sender": owner,
                      "issue": {"id": 200, "number": 100},
                      "comment": {"user": owner, "author_association": "OWNER", "body": "UNTRUSTED"}}

    def test_event_is_wake_only_and_rejects_wrong_context(self):
        self.assertEqual(w.settings(self.env, self.event).issue_id, 200)
        for key, value in {"GITHUB_REF": "refs/heads/feature", "GITHUB_ACTOR": "other",
                           "GITHUB_ACTOR_ID": "1", "GITHUB_TRIGGERING_ACTOR": "other",
                           "GITHUB_RUN_ATTEMPT": "2", "PROJECT_REQUESTS_ENABLED": "false",
                           "PROJECT_REQUESTS_ENV_READY": "false", "GITHUB_WORKFLOW_REF": "evil"}.items():
            with self.subTest(key=key), self.assertRaises(w.Rejected):
                w.settings(self.env | {key: value}, self.event)
        for invalid in (self.event | {"action": "edited"},
                        self.event | {"issue": self.event["issue"] | {"pull_request": {}}},
                        self.event | {"issue": {"id": 123, "number": 100}},
                        self.event | {"comment": self.event["comment"] | {"author_association": "MEMBER"}}):
            with self.assertRaises(w.Rejected):
                w.settings(self.env, invalid)

    def test_schedule_optin_and_manual_no_input(self):
        schedule = self.env | {"GITHUB_EVENT_NAME": "schedule"}
        scheduled = {"schedule": "7,22,37,52 * * * *"}
        with self.assertRaises(w.Rejected):
            w.settings(schedule, scheduled)
        self.assertIsNone(w.settings(schedule | {"PROJECT_REQUESTS_SCHEDULE_ENABLED": "true"}, scheduled).apply_not_before)
        enabled_schedule = schedule | {"PROJECT_REQUESTS_SCHEDULE_ENABLED": "true"}
        self.assertEqual(w.settings(enabled_schedule, scheduled | {
            "repository": self.event["repository"]}).run_id, 777)
        for event in ({"schedule": "invalid"}, scheduled | {"repository": {"id": 1}}):
            with self.assertRaises(w.Rejected):
                w.settings(enabled_schedule, event)
        manual = self.env | {"GITHUB_EVENT_NAME": "workflow_dispatch"}
        self.assertEqual(w.settings(manual, self.event).run_id, 777)
        with self.assertRaises(w.Rejected):
            w.settings(manual, self.event | {"inputs": {"unsafe": "text"}})

    def test_generic_failure_no_raw_secret_or_event_and_no_factory(self):
        called = []
        with tempfile.TemporaryDirectory() as d:
            event = Path(d) / "event.json"
            event.write_text(json.dumps(self.event), encoding="utf-8")
            out = []
            env = self.env | {"GITHUB_EVENT_PATH": str(event), "GITHUB_TOKEN": "SECRET",
                              "PROJECT_TOKEN": "SECRET", "PROJECT_REQUEST_LEDGER_TOKEN": "other"}
            self.assertEqual(w.main(env=env, output=out.append,
                                   ledger_factory=lambda *_: called.append(True)), 1)
            self.assertEqual(out, ["Project request scan failed or requires review. [CONFIGURATION_INVALID]"])
            self.assertFalse(called)

    def test_main_closes_ledger_workspace_on_success_and_failure(self):
        class Closable(FakeLedger):
            def __init__(self):
                super().__init__()
                self.closed = False
            def close(self):
                self.closed = True

        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "event.json"
            path.write_text(json.dumps(self.event), encoding="utf-8")
            env = self.env | {"GITHUB_EVENT_PATH": str(path), "GITHUB_TOKEN": "synthetic-one",
                              "PROJECT_TOKEN": "synthetic-two", "PROJECT_REQUEST_LEDGER_TOKEN": "synthetic-three",
                              "PROJECT_REQUEST_LEDGER_PROTECTED": "true", "PROJECT_REQUEST_LEDGER_ISOLATED": "true"}
            for fail in (False, True):
                ledger = Closable()
                ingress = FakeIngress([])
                ingress.head_ok = not fail
                output = []
                self.assertEqual(w.main(env=env, output=output.append,
                    ledger_factory=lambda *_: ledger, ingress_factory=lambda *_: ingress),
                    int(fail))
                self.assertTrue(ledger.closed)

    def test_workflow_secret_and_queue_boundaries(self):
        text = (ROOT / ".github/workflows/project-requests.yml").read_text(encoding="utf-8")
        gate, process = text.split("\n  process:\n", 1)
        self.assertNotIn("PROJECT_TOKEN", gate)
        self.assertNotIn("environment:", gate)
        self.assertNotIn("concurrency:", gate)
        self.assertIn("needs: gate", process)
        self.assertIn("group: project-automation\n      cancel-in-progress: false\n      queue: max", process)
        self.assertIn("environment: project-requests", process)
        self.assertNotIn("contents: write", text)
        self.assertNotIn("issues: write", text)
        self.assertNotIn("github.event.comment.body", text)
        self.assertNotIn("pull_request_target:", text)
        self.assertIn("persist-credentials: false", process)
        self.assertIn("PROJECT_REQUEST_LEDGER_TOKEN: ${{ secrets.PROJECT_REQUEST_LEDGER_TOKEN }}", process)


class EndToEndMocks(unittest.TestCase):
    def test_real_p3_executor_with_durable_ledger_preview_apply_and_replay(self):
        from tools.project_api import ProjectAPI
        from tools.project_request_ledger import Ledger
        from test_project_request_ledger import FakeGit, ANCHOR
        from test_project_api import FakeGitHub
        fake = FakeGitHub()
        api = ProjectAPI(fake)
        fake.registered = True
        fake.values.update(status="status_todo", category="category_task", target="target_now")
        req = envelope(101, apply=False, event="working", number=7,
                       expected_revision="2026-12-27T00:00:01Z", expected_status="todo",
                       expected_next_step_code="clear", next_step_code="working")
        git = FakeGit()
        self.assertTrue(w.process(FakeIngress([req]), Ledger(git, ANCHOR), lambda: api,
                                  cfg(apply=False), clock=lambda: NOW))
        self.assertFalse(fake.writes)
        self.assertEqual(Ledger(git, ANCHOR).read().terminal[101].state, "previewed")
        applied = replace(req, comment_id=102, request=replace(req.request, apply=True))
        self.assertTrue(w.process(FakeIngress([applied]), Ledger(git, ANCHOR), lambda: api,
                                  cfg(), clock=lambda: NOW))
        writes = list(fake.writes)
        self.assertTrue(writes)
        self.assertEqual(fake.values["target"], "target_now")
        self.assertEqual(Ledger(git, ANCHOR).read().terminal[102].state, "succeeded")
        self.assertTrue(w.process(FakeIngress([applied]), Ledger(git, ANCHOR), lambda: api,
                                  cfg(), clock=lambda: NOW))
        self.assertEqual(fake.writes, writes)
        # A removed/unregistered item must never be added through P9.
        fake.registered = False
        removed = replace(req, comment_id=103, request=replace(req.request, apply=True))
        self.assertFalse(w.process(FakeIngress([removed]), Ledger(git, ANCHOR), lambda: api,
                                   cfg(), clock=lambda: NOW))
        self.assertEqual(fake.writes, writes)
        self.assertEqual(Ledger(git, ANCHOR).read().terminal[103].state, "failed")
