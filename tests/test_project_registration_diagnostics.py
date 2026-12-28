"""P7 initial registration fault models and public diagnostics (offline only)."""
import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_project_api import FakeGitHub, content
from tools import project_workflow as workflow
from tools.project_api import ProjectError
from tools.project_diagnostics import UpdateDiagnostic
from tools.project_update import main

REV = "2026-12-27T00:00:01Z"
NEXT_REV = "2026-12-27T00:02:00Z"


class RegistrationDiagnosticsTests(unittest.TestCase):
    def args(self, *, revision=REV, register=True):
        args = ["--repository", "dj-kata/sdvx_helper", "--number", "7",
                "--kind", "issue", "--event", "working",
                "--expected-revision", revision, "--expected-status", "todo",
                "--expected-category", "clear", "--expected-next-step-code", "clear",
                "--next-step-code", "working", "--apply"]
        return args + (["--register", "theme"] if register else ["--category", "theme"])

    def run_cli(self, fake, *, diagnostic=True, args=None):
        out = []
        code = main(self.args() if args is None else args, client_factory=lambda: fake,
                    output=out.append, workflow_diagnostics=diagnostic)
        return code, out

    def test_late_default_workflow_change_stops_before_first_field_and_recovery(self):
        for diagnostic in (False, True):
            with self.subTest(diagnostic=diagnostic):
                fake = FakeGitHub()
                fake.add_default_status = None
                initial_reads = 0

                def late_default(server, variables):
                    nonlocal initial_reads
                    if variables["cursor"] is None:
                        initial_reads += 1
                        if initial_reads == 2:
                            # Model an asynchronous standard workflow;
                            # not evidence of the real incident's cause.
                            server.values["status"] = "status_todo"
                            server.item_revision = NEXT_REV

                fake.read_hook = late_default
                code, out = self.run_cli(fake, diagnostic=diagnostic)
                self.assertEqual(code, UpdateDiagnostic.STATE_OR_UNCERTAIN_RECHECK
                                 if diagnostic else 5)
                self.assertEqual(out, ["PARTIAL_OR_UNCERTAIN_UPDATE_RECHECK"])
                self.assertEqual(fake.writes, [("add",)])
                self.assertEqual(fake.values["status"], "status_todo")
                self.assertIsNone(fake.values["category"])
                fake.read_hook = None
                # A new request after explicit re-read, not an automatic retry.
                code, out = self.run_cli(fake, args=self.args(register=False))
                self.assertEqual((code, out), (0, ["UPDATE_VERIFIED"]))
                self.assertEqual(fake.writes.count(("add",)), 1)
                self.assertEqual(fake.values["status"], "status_in_progress")
                self.assertEqual(fake.values["category"], "category_theme")

    def test_revision_failure_after_attempt_redacted_to_uncertain(self):
        for after_add in (False, True):
            with self.subTest(after_add=after_add):
                fake = FakeGitHub()

                def change_content(server):
                    if not after_add or server.registered:
                        server.raw_content = content(revision=NEXT_REV)

                fake.content_hook = change_content
                code, out = self.run_cli(fake)
                self.assertEqual(code, UpdateDiagnostic.STATE_OR_UNCERTAIN_RECHECK
                                 if after_add else UpdateDiagnostic.PUBLIC_REVISION_RECHECK)
                self.assertEqual(fake.writes, [("add",)] if after_add else [])
                self.assertEqual(out, ["PARTIAL_OR_UNCERTAIN_UPDATE_RECHECK"]
                                 if after_add else ["UPDATE_BLOCKED"])
                # No silent refresh of the expected public revision.
                if after_add:
                    self.assertEqual(self.run_cli(fake)[0], UpdateDiagnostic.PUBLIC_REVISION_RECHECK)
                    self.assertEqual(fake.writes, [("add",)])
                    code, out = self.run_cli(fake, args=self.args(revision=NEXT_REV, register=False))
                    self.assertEqual((code, out), (0, ["UPDATE_VERIFIED"]))
                    self.assertEqual(fake.writes.count(("add",)), 1)

    def test_readback_delay_uses_same_category_as_existing_conflict(self):
        fake = FakeGitHub()
        fake.omit_registration = True
        self.assertEqual(self.run_cli(fake)[0], UpdateDiagnostic.STATE_OR_UNCERTAIN_RECHECK)
        self.assertEqual(fake.writes, [("add",)])
        retry = self.args() + ["--retry-partial"]
        self.assertEqual(self.run_cli(fake, args=retry)[0], UpdateDiagnostic.STATE_OR_UNCERTAIN_RECHECK)
        self.assertEqual(fake.writes, [("add",)])
        # Once independently verified to be present, retry is explicit.
        fake.omit_registration = False
        self.assertEqual(self.run_cli(fake, args=retry)[0], 0)
        self.assertEqual(fake.writes.count(("add",)), 1)

        existing = FakeGitHub()
        existing.registered = True
        existing.values["status"] = "status_in_progress"
        self.assertEqual(self.run_cli(existing, args=self.args(register=False))[0],
                         UpdateDiagnostic.STATE_OR_UNCERTAIN_RECHECK)
        self.assertEqual(existing.writes, [])

    def test_api_failure_after_attempt_redacted_to_uncertain(self):
        for after_add in (False, True):
            with self.subTest(after_add=after_add):
                fake = FakeGitHub()
                original = fake.call

                def broken(query, variables, *, mutation=False):
                    if not after_add or (fake.registered and query.startswith("query Item")):
                        raise ProjectError("API_TEMPORARY_FAILURE")
                    return original(query, variables, mutation=mutation)

                with patch.object(fake, "call", side_effect=broken):
                    self.assertEqual(self.run_cli(fake)[0],
                                     UpdateDiagnostic.STATE_OR_UNCERTAIN_RECHECK
                                     if after_add else UpdateDiagnostic.API_OR_ACCESS_RECHECK)
                self.assertEqual(fake.writes, [("add",)] if after_add else [])

    def test_already_set_default_both_initial_states_are_allowed(self):
        for default in (None, "status_todo"):
            fake = FakeGitHub()
            fake.add_default_status = default
            self.assertEqual(self.run_cli(fake)[0], 0)
            self.assertEqual(fake.values["status"], "status_in_progress")
            self.assertEqual(fake.writes.count(("add",)), 1)

    def test_wrapper_only_emits_allowlisted_category_and_keeps_nonzero(self):
        event = {"repository": {"full_name": workflow.REPO}, "sender": {"login": workflow.OWNER},
                 "inputs": {"repository": "dj-kata/sdvx_helper", "number": "7",
                            "kind": "issue", "event": "working", "expected_revision": REV}}
        env = {"GITHUB_REPOSITORY": workflow.REPO, "GITHUB_REF": "refs/heads/main",
               "GITHUB_ACTOR": workflow.OWNER, "GITHUB_TRIGGERING_ACTOR": workflow.OWNER,
               "GITHUB_RUN_ATTEMPT": "1", "GITHUB_EVENT_NAME": "workflow_dispatch",
               "PROJECT_AUTOMATION_ENABLED": "true", "PROJECT_TOKEN": "SYNTHETIC_PRIVATE_TOKEN"}
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "event.json"
            path.write_text(json.dumps(event), encoding="utf-8")
            env["GITHUB_EVENT_PATH"] = str(path)
            cases = [(int(code), f"Project automation failed: {code.name}. Recheck before retrying; no automatic retry.\n")
                     for code in UpdateDiagnostic]
            cases += [(77, "Project automation failed or was not authorized.\n")]
            for rc, expected in cases:
                with self.subTest(rc=rc):
                    def runner(args, **kwargs):
                        self.assertEqual(args[2], "--workflow-diagnostic-exit")
                        self.assertEqual(kwargs["stdout"], subprocess.DEVNULL)
                        self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
                        self.assertFalse(kwargs["shell"])
                        return subprocess.run(
                            [sys.executable, "-c",
                             f"import sys;print('PRIVATE ITEM ID');"
                             f"print('PRIVATE TOKEN',file=sys.stderr);sys.exit({rc})"], **kwargs)
                    output = io.StringIO()
                    with contextlib.redirect_stdout(output):
                        self.assertEqual(workflow.run("update", env, runner=runner), 1)
                    self.assertEqual(output.getvalue(), expected)
                    self.assertNotIn("PRIVATE", output.getvalue())

    def test_real_entrypoint_protocol_with_invalid_synthetic_token_no_api(self):
        # Whitespace guarantees the CLI refuses this synthetic token before
        # constructing any GraphQL request. Exercise the actual child script,
        # including the fixed flag, without real credentials or network.
        event = {"repository": {"full_name": workflow.REPO}, "sender": {"login": workflow.OWNER},
                 "inputs": {"repository": "dj-kata/sdvx_helper", "number": "7",
                            "kind": "issue", "event": "working", "expected_revision": REV}}
        env = {"GITHUB_REPOSITORY": workflow.REPO, "GITHUB_REF": "refs/heads/main",
               "GITHUB_ACTOR": workflow.OWNER, "GITHUB_TRIGGERING_ACTOR": workflow.OWNER,
               "GITHUB_RUN_ATTEMPT": "1", "GITHUB_EVENT_NAME": "workflow_dispatch",
               "PROJECT_AUTOMATION_ENABLED": "true", "PROJECT_TOKEN": "SYNTHETIC INVALID TOKEN"}
        # Preserve the host's process environment needed for Python startup
        # on Windows, but always replace PROJECT_TOKEN with the synthetic one.
        import os
        env = dict(os.environ) | env
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "event.json"
            path.write_text(json.dumps(event), encoding="utf-8")
            env["GITHUB_EVENT_PATH"] = str(path)
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(workflow.run("update", env), 1)
            self.assertEqual(output.getvalue(),
                "Project automation failed: API_OR_ACCESS_RECHECK. Recheck before retrying; no automatic retry.\n")

    def test_input_error_is_definitive_no_write(self):
        fake = FakeGitHub()
        code, out = self.run_cli(fake, args=self.args() + ["--number", "invalid-private"])
        self.assertEqual((code, out), (UpdateDiagnostic.INPUT_OR_CONFIGURATION_INVALID,
                                      ["INPUT_OR_CONFIGURATION_INVALID"]))
        self.assertFalse(fake.calls)
        self.assertFalse(fake.writes)

    def test_unknown_private_exception_never_leaks(self):
        fake = FakeGitHub()
        with patch.object(fake, "call", side_effect=RuntimeError("PRIVATE FIELD VALUE")):
            self.assertEqual(self.run_cli(fake), (UpdateDiagnostic.UNKNOWN_RECHECK,
                                                  ["UNEXPECTED_FAILURE"]))


if __name__ == "__main__":
    unittest.main()
