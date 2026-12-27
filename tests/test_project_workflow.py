"""Synthetic security-boundary tests. No API calls or Project credentials."""
import contextlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from tools import project_workflow as w


class ProjectWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.env = {
            "GITHUB_REPOSITORY": w.REPO,
            "GITHUB_REF": "refs/heads/main",
            "GITHUB_ACTOR": w.OWNER,
            "GITHUB_TRIGGERING_ACTOR": w.OWNER,
            "GITHUB_RUN_ATTEMPT": "1",
            "GITHUB_EVENT_NAME": "workflow_dispatch",
            "PROJECT_AUTOMATION_ENABLED": "true",
            "PROJECT_TOKEN": "synthetic-not-a-secret",
        }
        self.inputs = {
            "repository": "dj-kata/sdvx_helper",
            "number": "76",
            "kind": "issue",
            "event": "review",
            "next_step_code": "review",
            "expected_revision": "2026-12-27T10:11:12Z",
            "expected_status": "in_progress",
            "expected_action": "clear",
            "expected_next_step_code": "working",
        }

    def event(self, inputs=None):
        return {
            "repository": {"full_name": w.REPO},
            "sender": {"login": w.OWNER},
            "inputs": self.inputs if inputs is None else inputs,
        }

    def test_update_dryrun_command(self):
        args = w.build_command("update", self.env, self.event())
        self.assertEqual(Path(args[1]), w.ROOT / "tools" / "project_update.py")
        self.assertNotIn("--apply", args)
        self.assertNotIn("--register", args)
        self.assertIn("--expected-revision", args)
        self.assertNotIn(self.env["PROJECT_TOKEN"], args)
        self.assertEqual(args[args.index("--repository") + 1], self.inputs["repository"])

    def test_apply_needs_explicit_enable_and_boolean(self):
        data = self.inputs | {"apply": True}
        with self.assertRaises(w.Rejected):
            w.build_command("update", self.env, self.event(data))
        self.env["PROJECT_AUTOMATION_APPLY_ENABLED"] = "true"
        self.assertIn("--apply", w.build_command("update", self.env, self.event(data)))
        for value in ["True", "0", "no", 1, None]:
            with self.subTest(value=value), self.assertRaises(w.Rejected):
                w.build_command("update", self.env, self.event(data | {"apply": value}))
        self.assertNotIn("--apply", w.build_command("update", self.env, self.event(data | {"apply": "false"})))

    def test_no_untrusted_context(self):
        for k, v in {
            "GITHUB_REPOSITORY": "other/repo",
            "GITHUB_REF": "refs/heads/feature",
            "GITHUB_ACTOR": "stranger",
            "GITHUB_TRIGGERING_ACTOR": "stranger",
            "GITHUB_RUN_ATTEMPT": "2",
            "GITHUB_EVENT_NAME": "issue_comment",
            "PROJECT_AUTOMATION_ENABLED": "false",
            "PROJECT_TOKEN": "",
        }.items():
            with self.subTest(key=k), self.assertRaises(w.Rejected):
                w.build_command("update", self.env | {k: v}, self.event())
        for bad in [
            self.event() | {"sender": {"login": "stranger"}},
            self.event() | {"repository": {"full_name": "other/repo"}},
        ]:
            with self.assertRaises(w.Rejected):
                w.build_command("update", self.env, bad)

    def test_reject_unknown_text_or_id(self):
        cases = {
            "repository": ["dj-kata/private-repo", "evil/repo; echo SECRET"],
            "number": ["0", "-1", "9999999999999999", "1;echo SECRET", True],
            "kind": ["other", "issue\nother"],
            "event": ["review;echo SECRET"],
            "next_step_code": ["secret project note"],
            "expected_revision": ["2026-02-30T00:00:00Z", "2026-12-27\nsecret"],
            "expected_status": ["private status"],
            "expected_action": ["private action"],
            "expected_next_step_code": ["private note"],
            "category": ["private category"],
            "expected_category": ["private category"],
            "resolved_action": ["private note"],
            "register": ["all"],
        }
        for key, values in cases.items():
            for value in values:
                with self.subTest(key=key, value=value), self.assertRaises(w.Rejected):
                    w.build_command("update", self.env, self.event(self.inputs | {key: value}))
        with self.assertRaises(w.Rejected):
            w.build_command("update", self.env, self.event(self.inputs | {"next_step": "secret text"}))

    def test_clear_vs_unset_and_retry(self):
        data = self.inputs | {"next_step_code": "clear", "expected_action": "unset"}
        args = w.build_command("update", self.env, self.event(data))
        self.assertIn("--clear-next-step", args)
        self.assertNotIn("--next-step-code", args)
        self.assertNotIn("--expected-action", args)
        retry_data = self.inputs | {"retry_partial": True}
        dryrun = w.build_command("update", self.env, self.event(retry_data))
        self.assertIn("--retry-partial", dryrun)
        self.assertNotIn("--apply", dryrun)
        with self.assertRaises(w.Rejected):
            w.build_command("update", self.env, self.event(retry_data | {"apply": True}))
        self.env["PROJECT_AUTOMATION_APPLY_ENABLED"] = "true"
        args = w.build_command("update", self.env, self.event(retry_data | {"apply": True}))
        self.assertEqual(args, dryrun + ["--apply"])

    def test_reconcile_manual_and_schedule(self):
        args = w.build_command("reconcile", self.env, self.event({}))
        self.assertEqual(Path(args[1]), w.ROOT / "tools" / "project_reconcile.py")
        self.assertNotIn("--apply", args)
        with self.assertRaises(w.Rejected):
            w.build_command("reconcile", self.env, self.event({"note": "private"}))
        env = self.env | {"GITHUB_EVENT_NAME": "schedule", "GITHUB_REPOSITORY_ID": "1513457188"}
        scheduled = {"schedule": "17 * * * *"}
        with self.assertRaises(w.Rejected):
            w.build_command("reconcile", env, scheduled)
        env["PROJECT_RECONCILE_SCHEDULE_ENABLED"] = "true"
        self.assertNotIn("--apply", w.build_command("reconcile", env, scheduled))
        env["PROJECT_RECONCILE_AUTO_APPLY"] = "true"
        with self.assertRaises(w.Rejected):
            w.build_command("reconcile", env, scheduled)
        env["PROJECT_AUTOMATION_APPLY_ENABLED"] = "true"
        self.assertIn("--apply", w.build_command("reconcile", env, scheduled))
        for event in ({"schedule": "* * * * *"}, scheduled | {"repository": {"full_name": "other/repo"}}):
            with self.subTest(event=event), self.assertRaises(w.Rejected):
                w.build_command("reconcile", env, event)
        self.assertIn("--apply", w.build_command("reconcile", env, scheduled | {
            "repository": {"full_name": w.REPO, "id": 1513457188, "private": False}}))
        with self.assertRaises(w.Rejected):
            w.build_command("reconcile", env | {"GITHUB_REPOSITORY_ID": "1"}, scheduled)

    def test_schedule_rechecks_fixed_repository_before_cli(self):
        expected = {"id": 1513457188, "full_name": w.REPO, "private": False,
                    "default_branch": "main"}
        class Response(io.BytesIO):
            status = 200
            def geturl(self):
                return w.REPO_API
        def verify(env, value=expected):
            def open_mock(req, timeout):
                self.assertEqual(req.full_url, w.REPO_API)
                self.assertEqual(req.method, "GET")
                return Response(json.dumps(value).encode())
            w.verify_schedule_repository(env, opener=open_mock)

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "schedule.json"
            path.write_text(json.dumps({"schedule": "17 * * * *"}), encoding="utf-8")
            env = self.env | {"GITHUB_EVENT_NAME": "schedule", "GITHUB_REPOSITORY_ID": "1513457188",
                              "PROJECT_RECONCILE_SCHEDULE_ENABLED": "true",
                              "GITHUB_EVENT_PATH": str(path), "GITHUB_TOKEN": "synthetic-read-token"}
            calls = []
            def fake_runner(args, **kwargs):
                self.assertNotIn("GITHUB_TOKEN", kwargs["env"])
                calls.append(args)
                return subprocess.CompletedProcess(args, 0)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(w.run("reconcile", env, runner=fake_runner,
                                       repository_verifier=verify), 0)
                for bad in ({"id": 999}, {"private": True}, {"default_branch": "other"}):
                    self.assertEqual(w.run("reconcile", env, runner=fake_runner,
                        repository_verifier=lambda e: verify(e, expected | bad)), 1)
            self.assertEqual(len(calls), 1)

    def test_public_log_only_generic_even_when_cli_leaks(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "event.json"
            path.write_text(json.dumps(self.event()), encoding="utf-8")
            env = self.env | {"GITHUB_EVENT_PATH": str(path)}

            def fake_runner(args, **kwargs):
                self.assertFalse(kwargs["shell"])
                self.assertEqual(kwargs["stdout"], subprocess.DEVNULL)
                self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
                return subprocess.run(
                    [args[0], "-c", "import sys; print('PRIVATE TITLE'); print('PRIVATE TOKEN', file=sys.stderr)"],
                    **kwargs,
                )

            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(w.run("update", env, runner=fake_runner), 0)
            self.assertEqual(output.getvalue(), "Project automation command completed successfully.\n")

    def test_failure_never_echoes_exception_or_event(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "event.json"
            path.write_text(json.dumps(self.event()), encoding="utf-8")
            env = self.env | {"GITHUB_EVENT_PATH": str(path)}
            def broken_runner(*args, **kwargs):
                raise RuntimeError("Private Project contents or token")
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(w.run("update", env, runner=broken_runner), 1)
                path.write_text("not JSON private contents", encoding="utf-8")
                self.assertEqual(w.run("update", env, runner=broken_runner), 1)
            self.assertEqual(output.getvalue(), "Project automation failed or was not authorized.\n" * 2)

    def test_workflow_does_not_interpolate_public_inputs_or_expose_secret_to_gate(self):
        text = (w.ROOT / ".github" / "workflows" / "project-update.yml").read_text(encoding="utf-8")
        self.assertIn("workflow_dispatch:", text)
        self.assertNotIn("issue_comment:", text)
        self.assertNotIn("pull_request_target:", text)
        self.assertNotIn("${{ inputs.", text)
        self.assertNotIn("${{ github.event.inputs.", text)
        self.assertIn("concurrency:\n  group: project-automation\n  cancel-in-progress: false\n  queue: max", text)
        before, gated = text.split("\n  update:\n", 1)
        self.assertNotIn("PROJECT_TOKEN", before)
        self.assertNotIn("environment: project-automation", before)
        self.assertIn("permissions: {}", before)
        self.assertIn("needs: gate", gated)
        self.assertIn("github.ref == 'refs/heads/main'", gated)
        self.assertIn("github.actor == 'dj-kata'", gated)
        self.assertIn("github.triggering_actor == 'dj-kata'", gated)
        self.assertIn("environment: project-automation", gated)
        self.assertIn("persist-credentials: false", gated)
        self.assertIn("run: python tools/project_workflow.py update", gated)
