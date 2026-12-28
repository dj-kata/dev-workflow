"""Public-safe startup diagnostics; synthetic only, no external requests."""
from contextlib import redirect_stdout, redirect_stderr
from datetime import timedelta
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
import urllib.error

from tools import project_request_worker as w
from tools import project_request_witness as witness
from tools.project_request_ledger import Ledger, LedgerError
from tools.project_request_ingress import IngressClient, IngressError
import test_project_request_worker as worker_fixtures
from test_project_request_worker import FakeIngress, FakeLedger, SHA, NOW, ROOT, START, D, ts, envelope
from test_project_request_ingress import Rest, REPO, ISSUE
from test_project_request_witness import Pair, EPOCH

CANARY = "sensitive-synthetic-value\n::warning::must-not-be-logged"
FAIL = "Project request scan failed or requires review. "
SUCCESS = "Project request scan completed; verify the private receipt."


class StartupDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        context = worker_fixtures.ContextTests()
        context.setUp()
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name) / "event.json"
        self.event = {k: context.event[k] for k in ("repository", "sender")}
        self.event.update(ref="main", inputs=None, workflow="project-requests.yml")
        self.path.write_text(json.dumps(self.event), encoding="utf-8")
        self.env = context.env | {
            "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_EVENT_PATH": str(self.path),
            "PROJECT_REQUEST_ISSUE_NUMBER": "123", "PROJECT_REQUEST_ISSUE_ID": "789",
            "GITHUB_TOKEN": "synthetic-automatic", "PROJECT_TOKEN": "synthetic-project",
            "PROJECT_REQUEST_LEDGER_TOKEN": "synthetic-ledger", "PROJECT_REQUEST_WITNESS_TOKEN": "synthetic-witness",
            "PROJECT_REQUEST_LEDGER_MODE": "free-private-witness",
            "PROJECT_REQUEST_LEDGER_ISOLATED": "true",
            "PROJECT_REQUEST_LEDGER_FREE_RISK_ACCEPTED": "true",
            "PROJECT_REQUEST_LEDGER_REPOSITORY_ID": "654",
            "PROJECT_REQUEST_WITNESS_REPOSITORY_ID": "987",
            "PROJECT_REQUEST_LEDGER_ANCHOR": "a"*40,
            "PROJECT_REQUEST_WITNESS_ANCHOR": "b"*40,
            "PROJECT_REQUEST_WITNESS_EPOCH": EPOCH,
            "PROJECT_AUTOMATION_APPLY_ENABLED": "false",
            "PROJECT_REQUESTS_APPLY_ENABLED": "false",
            "PROJECT_REQUESTS_STANDING_ENABLED": "false",
            "PROJECT_REQUESTS_SCHEDULE_ENABLED": "false",
        }
        self.project = Mock(side_effect=AssertionError(CANARY))
        self.rest = Rest()
        self.rest.values[REPO]["id"] = w.REPO_ID
        self.rest.values[REPO + "/git/ref/heads/main"] = {
            "ref":"refs/heads/main", "url": REPO + "/git/refs/heads/main",
            "object": {"type":"commit", "sha": SHA}}
        self.pair = Pair()
        self.ledger = Mock(return_value=self.pair.fresh())
        self.ingress = Mock(side_effect=lambda token, cfg: IngressClient(
            token, cfg, opener=self.rest.open, now=lambda: NOW))

    def run_worker(self, expected=None, *, env=None, separation=None, ledger=None, ingress=None):
        out, stdout, stderr = [], io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            status = w.main(env=self.env if env is None else env, output=out.append,
                separation_check=separation or Mock(), ledger_factory=ledger or self.ledger,
                ingress_factory=ingress or self.ingress, api_factory=self.project,
                clock=lambda: NOW)
        self.assertEqual(status, int(expected is not None))
        self.assertEqual(out, [SUCCESS if expected is None else FAIL + "[" + expected + "]"])
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue(), "")
        self.assertNotIn(CANARY, str(out))
        self.project.assert_not_called()
        self.assertEqual(self.pair.l.writes, [])
        self.assertEqual(self.pair.w.writes, [])

    def test_empty_manual_real_ingress_and_pair(self):
        self.run_worker()
        self.assertTrue(any(path.endswith("/comments?per_page=100&page=1") for _, path in self.rest.calls))
        self.assertTrue(all(method == "GET" for method, _ in self.rest.calls))

    def test_event_context_failures(self):
        for changes in ({"GITHUB_TRIGGERING_ACTOR": CANARY}, {"GITHUB_WORKFLOW_REF": CANARY},
                        {"GITHUB_RUN_ID": CANARY}, {"GITHUB_EVENT_PATH": str(self.path)+".missing"}):
            with self.subTest(change=tuple(changes)):
                self.run_worker("WORKFLOW_CONTEXT_INVALID", env=self.env | changes)
        for event in (self.event | {"inputs": {"unexpected": CANARY}},
                      self.event | {"sender": {"login": CANARY}}, self.event | {"repository": None}):
            self.path.write_text(json.dumps(event), encoding="utf-8")
            self.run_worker("WORKFLOW_CONTEXT_INVALID")
        self.path.write_text('{"private":'+CANARY, encoding="utf-8")
        self.run_worker("WORKFLOW_CONTEXT_INVALID")
        self.ledger.assert_not_called()
        self.ingress.assert_not_called()

    def test_configuration_failures(self):
        for changes in ({"PROJECT_REQUESTS_ENV_READY": "false"}, {"PROJECT_REQUEST_ISSUE_ID": CANARY},
                        {"PROJECT_REQUESTS_NOT_BEFORE": CANARY}, {"PROJECT_REQUEST_LEDGER_MODE": CANARY},
                        {"PROJECT_TOKEN": ""}, {"PROJECT_TOKEN": self.env["GITHUB_TOKEN"]},
                        {"PROJECT_TOKEN": CANARY}, {"GITHUB_TOKEN": "has whitespace"},
                        {"PROJECT_REQUEST_LEDGER_TOKEN": CANARY},
                        {"PROJECT_REQUEST_WITNESS_TOKEN": CANARY},
                        {"PROJECT_REQUEST_INDIVIDUAL_APPROVALS": CANARY}):
            with self.subTest(change=tuple(changes)):
                self.run_worker("CONFIGURATION_INVALID", env=self.env | changes)
        self.ledger.assert_not_called()
        for changes in ({"PROJECT_REQUEST_LEDGER_REPOSITORY_ID": CANARY},
                        {"PROJECT_REQUEST_WITNESS_ANCHOR": CANARY},
                        {"PROJECT_REQUEST_WITNESS_EPOCH": CANARY},
                        {"PROJECT_REQUEST_WITNESS_CHECKPOINT": CANARY}):
            with self.subTest(change=tuple(changes)):
                self.run_worker("CONFIGURATION_INVALID", env=self.env | changes, ledger=Ledger.from_env)
        self.ingress.assert_not_called()

    def test_private_read_classification(self):
        for code, result in (
            ("LEDGER_API_FAILED", "PRIVATE_STORAGE_ACCESS_RECHECK"),
            ("LEDGER_FETCH_FAILED", "PRIVATE_STORAGE_ACCESS_RECHECK"),
            ("LEDGER_FETCH_TIMEOUT", "PRIVATE_STORAGE_ACCESS_RECHECK"),
            ("LEDGER_REPOSITORY_IDENTITY_MISMATCH", "PRIVATE_STORAGE_VALIDATION_RECHECK"),
            ("WITNESS_PENDING_GLOBAL_HOLD", "PRIVATE_STORAGE_VALIDATION_RECHECK"),
            (CANARY, "PRIVATE_STORAGE_VALIDATION_RECHECK")):
            with self.subTest(code=code):
                ledger = Mock()
                ledger.unresolved.side_effect = LedgerError(code)
                self.run_worker(result, ledger=Mock(return_value=ledger))
                ledger.close.assert_called_once()
        ledger = Mock()
        ledger.unresolved.side_effect = RuntimeError(CANARY)
        self.run_worker("UNKNOWN_RECHECK", ledger=Mock(return_value=ledger))

    def test_storage_real_validation_and_transport_boundary(self):
        # Actual Ledger validates checkpoint against its empty anchored history.
        book = self.pair.fresh()
        book.checkpoint = "c"*40
        self.run_worker("PRIVATE_STORAGE_VALIDATION_RECHECK", ledger=Mock(return_value=book))
        # Actual REST client maps a transport error before repository identity.
        from tools.project_request_ledger import GitHubLedgerAPI
        api = GitHubLedgerAPI("synthetic", 654, opener=Mock(
            open=Mock(side_effect=urllib.error.URLError(CANARY))))
        self.run_worker("PRIVATE_STORAGE_ACCESS_RECHECK",
                        ledger=Mock(return_value=Ledger(api, "a"*40)))

    def test_ingress_failures_before_project(self):
        for failure in ("head", "pagination"):
            with self.subTest(failure=failure):
                if failure == "head":
                    self.rest.values[REPO + "/git/ref/heads/main"]["object"]["sha"] = "b"*40
                else:
                    self.rest.values[REPO + "/git/ref/heads/main"]["object"]["sha"] = SHA
                    self.rest.values[ISSUE]["comments"] = 1
                self.run_worker("PUBLIC_INGRESS_RECHECK")

    def test_separation_404_only_accepted(self):
        def scenario(token, status):
            def response(req, timeout):
                if req.get_header("Authorization") == "Bearer " + token:
                    if status == "transport":
                        raise urllib.error.URLError(CANARY)
                    if status == 200:
                        return io.BytesIO(CANARY.encode())
                    raise urllib.error.HTTPError(req.full_url, status, CANARY, {}, io.BytesIO(CANARY.encode()))
                raise urllib.error.HTTPError(req.full_url, 404, CANARY, {}, io.BytesIO())
            return lambda env: witness.verify_writer_separation(env, opener=Mock(open=Mock(side_effect=response)))
        self.run_worker(separation=scenario(self.env["GITHUB_TOKEN"], 404))
        self.ledger.reset_mock()
        self.ingress.reset_mock()
        for token_key in ("GITHUB_TOKEN", "PROJECT_TOKEN", "PROJECT_REQUEST_LEDGER_TOKEN", "PROJECT_REQUEST_WITNESS_TOKEN"):
            for status in (200, 401, 403, 429, 302, 500, "transport"):
                code = "CREDENTIAL_SEPARATION_RECHECK"
                if token_key == "GITHUB_TOKEN":
                    code = {401:"AUTOMATIC_TOKEN_AUTHENTICATION_RECHECK",
                            403:"AUTOMATIC_TOKEN_FORBIDDEN_RECHECK",
                            "transport":"AUTOMATIC_TOKEN_TRANSPORT_RECHECK"}.get(status,"AUTOMATIC_TOKEN_SCOPE_RECHECK")
                with self.subTest(token_key=token_key, status=status):
                    self.run_worker(code, separation=scenario(self.env[token_key], status))
        self.ledger.assert_not_called()
        self.ingress.assert_not_called()

    def test_processing_and_cleanup_not_disclosed(self):
        orphan = FakeLedger()
        orphan.records[123] = ("b"*64, 42)
        self.run_worker("UNKNOWN_RECHECK", ledger=Mock(return_value=orphan),
                        ingress=Mock(return_value=FakeIngress()))
        ledger = Mock()
        ledger.unresolved.return_value = ()
        ledger.close.side_effect = RuntimeError(CANARY)
        self.run_worker("UNKNOWN_RECHECK", ledger=Mock(return_value=ledger))
        ledger.close.assert_called_once()

    def test_private_request_failure_is_not_startup_diagnostic(self):
        # A real approved candidate reaches claim, but the same storage error
        # as at startup must not expose receipt/mutation progress.
        book = FakeLedger()
        env = self.env | {
            "PROJECT_AUTOMATION_APPLY_ENABLED": "true",
            "PROJECT_REQUESTS_APPLY_ENABLED": "true",
            "PROJECT_REQUESTS_APPLY_NOT_BEFORE": ts(START),
            "PROJECT_REQUEST_INDIVIDUAL_APPROVALS": json.dumps({
                "version": 1, "not_before": ts(START),
                "expires_at": ts(NOW + timedelta(minutes=5)),
                "approvals": [{"request_id": 101, "digest": D, "decision": "approve"}]})
        }
        # Simulate a failed claim without giving the caller Project access.
        with patch.object(book, "claim", side_effect=LedgerError("LEDGER_API_FAILED")) as claim:
            self.run_worker("UNKNOWN_RECHECK", env=env, ledger=Mock(return_value=book),
                            ingress=Mock(return_value=FakeIngress([envelope()])))
            claim.assert_called_once()
        self.assertEqual(book.records, {})

    def test_cli_no_traceback_for_invalid_context(self):
        import os
        result = subprocess.run([sys.executable, str(ROOT/"tools/project_request_worker.py")],
            env=os.environ | self.env | {"GITHUB_WORKFLOW_REF": CANARY},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout.strip(), FAIL + "[WORKFLOW_CONTEXT_INVALID]")
        self.assertEqual(result.stderr, "")


if __name__ == "__main__":
    unittest.main()
