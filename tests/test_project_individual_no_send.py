"""R22: distinguish a proven-unsent failure from dispatch uncertainty."""
import json
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.error import URLError

from tools import project_api as api, project_request_worker as worker
from tools.project_individual_budget import Budget, BudgetError
from tools.project_request_ledger import LedgerError
from tools.project_update import execute, Result
from test_project_individual_b1 import Pilot, Project, PULL, NOW, START, OLD, NEW, ctrl, wire, limits


class NoSend(unittest.TestCase):
    def assert_failed(self, p):
        self.assertFalse(p.run())
        self.assertEqual(p.project.writes, [])
        self.assertEqual(p.book.events, [("claim", 101), ("finish", "failed")])
        self.assertFalse(p.book.unresolved())
        before = list(p.book.events)
        p.hook = None
        p.project.headers = limits("graphql")
        p.values[PULL]["merged"] = True
        self.assertTrue(p.run())  # same terminal request never replays
        self.assertEqual(p.book.events, before)

    def test_post_claim_budget_or_control(self):
        for case in ("budget", "control"):
            with self.subTest(case=case):
                p = Pilot()
                hit = []
                def fail(url):
                    if p.book.records:
                        if case == "budget":
                            p.project.headers = {}
                            hit.append(case)
                        elif url == PULL:
                            p.values[PULL]["merged"] = False
                            hit.append(case)
                p.hook = fail
                self.assert_failed(p)
                self.assertTrue(hit)

    def test_first_adapter_write_guard_failed_before_dispatch(self):
        p = Pilot()
        hit = []
        def fail(url):
            if url == PULL and p.control_calls().count(PULL) == 2:
                # First read: before claim; second: before executor;
                # third: adapter guard within P3's attempted boundary.
                hit.append(True)
                p.values[PULL]["merged"] = False
        p.hook = fail
        self.assert_failed(p)
        self.assertEqual(hit, [True])

    def test_shared_writer_failure_stays_hold(self):
        for case in ("quota", "verify", "finish"):
            p = Pilot()
            verify = p.book.verify_claim
            def fail(url):
                if p.book.records:
                    p.project.headers = {}
                    if case == "quota":
                        p.book.api.budget_observer({})
            def verify_claim(*args):
                if case == "verify":
                    raise LedgerError("synthetic")
                return verify(*args)
            p.hook = fail
            p.book.verify_claim = verify_claim
            p.book.fail_finish = case == "finish"
            with self.subTest(case=case), self.assertRaises(
                    (worker.Rejected, LedgerError, RuntimeError)):
                p.run()
            self.assertEqual(p.project.writes, [])
            self.assertEqual(p.book.terminal, {})
            self.assertTrue(p.book.unresolved())
            expected = [("claim", 101)] + ([("finish", "failed")] if case == "finish" else [])
            self.assertEqual(p.book.events, expected)

    def test_actual_graphql_transport_boundary(self):
        for case in ("guard", "open_lost", "response_lost", "wrong_id", "normal"):
            with self.subTest(case=case):
                p = Pilot(changes=2)
                state = p.project
                dispatched = []
                def open_(request, timeout):
                    self.assertEqual(request.full_url, api.API_URL)
                    data = json.loads(request.data)
                    mutation = data["query"].startswith("mutation ")
                    if mutation:
                        dispatched.append(data["query"])
                        if case == "open_lost":
                            # The client entered its transport, but our
                            # fixture cannot prove whether the server saw it.
                            raise URLError("unknown delivery")
                    obj = state.call(data["query"], data["variables"], mutation=mutation)
                    if mutation:
                        if case == "response_lost":
                            raise URLError("unknown response")
                        if case == "wrong_id":
                            for value in obj.values():
                                value["projectV2Item"]["id"] = "other"
                    response = wire.Response(api.API_URL, {"data": obj})
                    response.headers = limits("graphql")
                    return response
                p.project = api.GraphQLClient("synthetic", opener=type("FakeOpener", (), {
                    "open": staticmethod(open_)})())
                def control_failure(url):
                    if case == "guard" and url == PULL and p.control_calls().count(PULL) == 2:
                        p.values[PULL]["merged"] = False
                p.hook = control_failure
                if case == "normal":
                    self.assertTrue(p.run())
                    self.assertEqual(len(dispatched), 2)
                    self.assertEqual(p.book.terminal, {101: "succeeded"})
                elif case == "guard":
                    self.assertFalse(p.run())
                    self.assertEqual(dispatched, [])
                    self.assertEqual(p.book.terminal, {101: "failed"})
                else:
                    with self.assertRaises(worker.Rejected):
                        p.run()
                    self.assertEqual(len(dispatched), 1)
                    self.assertEqual(p.book.terminal, {})
                    self.assertTrue(p.book.unresolved())
                    self.assertEqual(len(state.writes), 0 if case == "open_lost" else 1)

    def test_executor_zero_count_does_not_prove_no_send(self):
        p = Pilot()
        def misreported(adapter, req):
            execute(adapter, req)
            return Result("UNCHANGED", 0)
        with self.assertRaises(worker.Rejected):
            p.run(executor=misreported)
        self.assertEqual(len(p.project.writes), 2)
        self.assertTrue(p.book.unresolved())

    def test_known_unsent_then_healthy_legacy_candidate(self):
        p = Pilot()
        old = wire.req_comment(ident=121, authorization="standing", repository=OLD[1],
                               expected_category="theme")
        p.comments(p.request, p.approval, old)
        p.cfg = replace(p.cfg, standing=worker.StandingPolicy(START, NOW+timedelta(hours=1),
            (((OLD[1], 61, "issue"), frozenset({"review"})),)))
        other = Project(OLD[1],2)
        other.raw_content["number"] = 61
        def fail(url):
            if url == PULL and p.book.records:
                p.values[PULL]["merged"] = False
        p.hook = fail
        projects = iter((p.project, other))
        with TemporaryDirectory() as tmp:
            path = Path(tmp)/"control.json"
            path.write_bytes(ctrl.canonical(dict(version=1, repositories=p.rows)))
            with patch.object(ctrl,"CONTROL_PATH",path), patch.object(ctrl.GrantV2,"verify_checkout"):
                self.assertFalse(worker.process(p.client(),p.book,
                       lambda: api.ProjectAPI(next(projects)), p.cfg, clock=lambda: p.now))
        self.assertEqual(p.project.writes, [])
        self.assertEqual(len(other.writes), 2)
        self.assertEqual(p.book.terminal, {101:"failed",121:"succeeded"})
        self.assertFalse(p.book.unresolved())

    def test_permission_floor_and_full_checkout(self):
        text = (Path(__file__).resolve().parents[1] / ".github/workflows/project-requests.yml").read_text(encoding="utf-8")
        process = text.split("\n  process:\n",1)[1]
        self.assertNotIn("pull-requests:", text)
        self.assertIn("contents: read", process)
        self.assertIn("issues: read", process)
        self.assertIn("actions: read", process)
        self.assertIn("fetch-depth: 0", process)

    def test_terminal_budget_ignores_only_irrelevant_resource_failure(self):
        now = [NOW]
        tick = [0]
        b = Budget(lambda: now[0], lambda: tick[0])
        b.set_job(NOW,1)
        for name, resource in b.EXPECTED.items():
            b.observer(name)(limits(resource))
        b.observer("project")({})
        b.observer("automatic")({})
        b.check_terminal()
        with self.assertRaises(BudgetError):
            b.check(NOW+timedelta(minutes=5))
        b.observer("witness")({})
        with self.assertRaises(BudgetError):
            b.check_terminal()

    def test_terminal_budget_checks_clock_and_job_not_grant(self):
        now = [NOW]
        tick = [0]
        b = Budget(lambda: now[0], lambda: tick[0])
        b.set_job(NOW,1)
        for name, resource in b.EXPECTED.items():
            b.observer(name)(limits(resource))
        with self.assertRaises(BudgetError):
            b.check(NOW)
        b.check_terminal()
        now[0] += timedelta(minutes=14)
        tick[0] += 840
        with self.assertRaises(BudgetError):
            b.check_terminal()
        # Invalid clock is latched even if another resource observes it.
        now[0] -= timedelta(minutes=14)
        b.observer("project")(limits("graphql"))
        with self.assertRaises(BudgetError):
            b.check_terminal()


if __name__ == "__main__":
    unittest.main()
