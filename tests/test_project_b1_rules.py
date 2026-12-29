"""P16 B1 documentation/transition contract; all Project calls are synthetic.

The scenario decision model below is an independent test-only checklist, not
an AI or an authorization implementation. Runtime remains P9/P3 unchanged.
"""
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
import json
import re
import subprocess
import sys
import tempfile
import unittest

from tools import sync
from tools.project_api import ProjectAPI, ProjectError
from tools.project_request_ingress import IngressError, REQUEST_EVENTS, parse_request
from tools.project_request_worker import StandingPolicy, bind_private_item_revision
from tools.project_update import execute
from test_project_api import FakeGitHub, content
from test_project_request_ingress import CONF, NOW, STAMP, req_comment

ROOT = Path(__file__).resolve().parents[1]
POLICY_DOC = ROOT / "workflow/project-updates.md"
# (scenario ID, hypothetical facts, expected *request decision*)
# Unspecified base facts are all valid; a real change is needed by default.
SCENARIOS = (
    ("initial", {"event": "working"}, "POST_CANDIDATE"),
    ("review", {"event": "review"}, "POST_CANDIDATE"),
    ("windows", {"event": "verification"}, "POST_CANDIDATE"),
    ("resume", {"event": "resume", "pending": True, "resolved": True,
                "auth": "individual"}, "POST_CANDIDATE"),
    ("decision", {"event": "decision"}, "POST_CANDIDATE"),
    ("multi-pr", {"event": "complete", "parent_done": False}, "HOLD"),
    ("pending", {"event": "review", "uncertain_prior": True}, "HOLD"),
    ("green-run", {"event": "verification", "uncertain_prior": True}, "HOLD"),
    ("unknown-values", {"event": "working", "facts_verified": False}, "MANUAL"),
    ("expired", {"event": "working", "scope_valid": False}, "MANUAL"),
    ("transfer", {"event": "working", "handoff_verified": False}, "HOLD"),
    ("protect-target", {"event": "working", "change_target": True}, "HOLD"),
    ("protect-action", {"event": "resume", "pending": True}, "HOLD"),
    ("no-github", {"event": "working", "post_permission": False}, "MANUAL"),
    ("unknown-post", {"event": "review", "unknown_post": True}, "HOLD"),
    ("completed", {"event": "complete", "terminal": "completed"}, "POST_CANDIDATE"),
    ("not-planned", {"event": "complete", "terminal": "not_planned"}, "HOLD"),
    ("merged-pr", {"event": "complete", "terminal": "merged"}, "POST_CANDIDATE"),
    ("closed-pr", {"event": "complete", "terminal": "closed_unmerged"}, "HOLD"),
    ("standing-resolve", {"event": "resume", "pending": True, "resolved": True,
                         "auth": "standing"}, "HOLD"),
    ("same-second", {"event": "verification", "strict_later": False}, "HOLD"),
    ("no-change", {"event": "working", "change_needed": False}, "NO_CHANGE"),
    ("manual-only", {"event": "working", "post_enabled": False}, "MANUAL"),
    ("unknown-rules", {"event": "working", "rules_verified": False}, "MANUAL"),
    ("old-private-state", {"event": "verification", "facts_verified": False}, "MANUAL"),
)


def checklist(event, *, change_needed=True, post_enabled=True, rules_verified=True,
              facts_verified=True, scope_valid=True, post_permission=True,
              uncertain_prior=False, unknown_post=False, strict_later=True,
              handoff_verified=True, change_target=False, pending=False,
              resolved=False, auth="standing", parent_done=True, terminal=None):
    """Independent checklist for examples, not a production gate or AI evaluation."""
    if uncertain_prior or unknown_post or not strict_later or not handoff_verified:
        return "HOLD"
    if change_target or (pending and (not resolved or auth != "individual")):
        return "HOLD"
    if event == "complete" and (not parent_done or terminal not in ("completed", "merged")):
        return "HOLD"
    if not change_needed:
        return "NO_CHANGE"
    if not all((post_enabled, rules_verified, facts_verified, scope_valid, post_permission)):
        return "MANUAL"
    return "POST_CANDIDATE"


def payload(event, **kw):
    values = dict(event=event, number=7, kind="issue", expected_status="in_progress",
                  expected_action="clear", expected_next_step_code="working",
                  next_step_code=event if event != "complete" else "clear",
                  authorization="standing", expected_category="task", register="none")
    values.update(kw)
    return req_comment(**values)


def permit(env, *, expiration=None):
    policy = StandingPolicy.parse(json.dumps({
        "version": 1, "not_before": STAMP,
        "expires_at": expiration or (NOW + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "items": [{"repository": env.request.repository, "number": env.request.number,
                   "kind": env.request.kind, "events": list(REQUEST_EVENTS)}]}))
    return policy.allows(env, NOW)


def fake_execute(env, *, state="OPEN", reason=None, registered=True):
    server = FakeGitHub()
    req = env.request
    server.registered = registered
    server.raw_content = content(req.kind, state=state, reason=reason, revision=STAMP)
    cfg = ProjectAPI(server).config
    server.values.update(
        status=None if req.expected_status == "clear" else "status_" + req.expected_status,
        category=None if req.expected_category == "clear" else "category_" + req.expected_category,
        action=None if req.expected_action == "clear" else "action_" + req.expected_action,
        next_step=None if req.expected_next_step_code == "clear" else cfg.next_steps[req.expected_next_step_code],
        target="target_now")
    return server, execute(ProjectAPI(server), req)


class B1Docs(unittest.TestCase):
    def test_entrypoints_and_templates(self):
        paths = {
            "AGENTS.md": "workflow/project-updates.md",
            "templates/agents-snippet.md": "docs/development/project-updates.md",
            "workflow/README.md": "project-updates.md",
            "workflow/issue-workflow.md": "project-updates.md",
            "workflow/handoff.md": "project-updates.md",
            "workflow/templates/task-issue.md": "project-update.md",
            "workflow/templates/pull-request.md": "project-update.md",
            "workflow/templates/progress-report.md": "project-update.md",
            "workflow/templates/final-report.md": "project-update.md",
            "workflow/templates/handoff.md": "project-update.md",
            "workflow/templates/project-update.md": "../project-updates.md",
        }
        for name, link in paths.items():
            with self.subTest(name=name):
                self.assertIn(f"]({link})", (ROOT / name).read_text(encoding="utf-8"))
        self.assertLess((ROOT / "AGENTS.md").stat().st_size, 32 * 1024)
        self.assertIn("L2", POLICY_DOC.read_text(encoding="utf-8"))

    def test_event_table_and_fields(self):
        doc = POLICY_DOC.read_text(encoding="utf-8")
        header = ("|event|発火条件・必要な根拠|発火させない条件|expected_status|"
                  "expected_category|expected_action|expected_next_step_code|next_step_code|"
                  "resolved_action|認可|更新予定|失敗時|")
        self.assertIn(header, doc)
        rows = re.findall(r"^\|`([a-z]+)`\|(.+)\|$", doc, re.M)
        self.assertEqual([row[0] for row in rows], list(REQUEST_EVENTS))
        for event, rest in rows:
            with self.subTest(event=event):
                self.assertEqual(len(rest.split("|")), 11)
                self.assertTrue(all(s.strip() for s in rest.split("|")))
        self.assertIn("item.updatedAt", doc)
        self.assertIn("UNCHANGED", doc)
        self.assertIn("reported_agent", doc)
        self.assertIn("Project更新依頼（未反映）", doc)
        self.assertIn("L3", doc)

    def test_synthetic_checklist_matches_documented_cases(self):
        doc = POLICY_DOC.read_text(encoding="utf-8")
        rows = dict(re.findall(
            r"^\|([a-z-]+)\|[^|]+\|\x60(POST_CANDIDATE|HOLD|MANUAL|NO_CHANGE)\x60\|", doc, re.M))
        self.assertEqual(set(rows), {name for name, _, _ in SCENARIOS})
        for name, facts, expected in SCENARIOS:
            with self.subTest(name=name):
                self.assertEqual(checklist(**facts), expected)
                self.assertEqual(rows[name], expected)

    def test_canonical_distribution_lifecycle(self):
        # Execute the public command on a temporary unrelated local Git repo.
        # No real downstream repository/credential/network is touched.
        sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT).decode().strip()
        # Reviewed main before B1. Keep the reference stable across future merge commits.
        old = "40b41a5e52f2c84ab9b6427dbfebc3c997ca0269"
        with tempfile.TemporaryDirectory() as folder:
            dst = Path(folder).resolve()
            def git(*args):
                return subprocess.run(["git", "-c", "user.name=Synthetic",
                                       "-c", "user.email=synthetic@example.invalid", *args],
                                      cwd=dst, check=True, capture_output=True)
            git("init", "-q")
            agents = dst / "AGENTS.md"
            agents.write_bytes(b"project-specific startup instructions\n")
            git("add", "AGENTS.md")
            git("commit", "-qm", "initial")
            raw = agents.read_bytes()
            cli = [sys.executable, str(ROOT / "tools/sync.py"), "--target", str(dst)]
            def run(ref, mode=None):
                args = cli + ["--ref", ref] + ([mode] if mode else [])
                return subprocess.run(args, cwd=ROOT, check=True, capture_output=True)
            run(old)
            git("add", ".")
            git("commit", "-qm", "prior synced version")
            base = dst / "docs/development"
            original = {p.relative_to(dst): p.read_bytes() for p in base.rglob("*") if p.is_file()}
            run(sha, "--dry-run")
            self.assertEqual(original, {p.relative_to(dst): p.read_bytes() for p in base.rglob("*")
                                        if p.is_file()})
            run(sha)
            run(sha, "--check")
            info = json.loads((base / sync.META).read_bytes())
            self.assertEqual(info["source_commit"], sha)
            self.assertEqual(info["status"], sync.version_status(info["version"]))
            self.assertEqual(info["version"], (ROOT / "VERSION").read_text().strip())
            self.assertEqual(info["files"], {p.relative_to(base).as_posix(): sha256(sync.lf(p.read_bytes())).hexdigest()
                                            for p in base.rglob("*.md")})
            self.assertIn("project-updates.md", info["files"])
            self.assertIn("templates/project-update.md", info["files"])
            self.assertEqual(sorted(info["files"]), sorted(k for k in sync.snapshot(sha) if k != sync.META))
            for doc in [*base.rglob("*.md"), ROOT / "AGENTS.md", ROOT / "templates/agents-snippet.md"]:
                for url in re.findall(r"\]\(([^)]+)\)", doc.read_text(encoding="utf-8")):
                    if url.startswith("https://"):
                        continue
                    parent = dst if doc.name == "agents-snippet.md" else doc.parent
                    self.assertTrue((parent / url).exists(), f"{doc.name}: {url}")
            self.assertEqual(agents.read_bytes(), raw)
            self.assertEqual(git("diff", "--", "AGENTS.md").stdout, b"")
            # Restore old docs after committing the managed update, never edit metadata.
            git("add", "docs/development")
            git("commit", "-qm", "new synced version")
            run(old, "--dry-run")
            run(old)
            run(old, "--check")
            self.assertEqual(original, {p.relative_to(dst): p.read_bytes() for p in base.rglob("*")
                                        if p.is_file()})
            self.assertEqual(agents.read_bytes(), raw)


class B1Contract(unittest.TestCase):
    def test_valid_events_match_unchanged_p9_p3(self):
        for event in REQUEST_EVENTS:
            with self.subTest(event=event):
                fields = {"expected_status": "todo", "expected_next_step_code": "clear"} if event == "working" else {}
                if event == "resume":
                    fields.update(authorization="individual", expected_action="review",
                                  expected_next_step_code="review", resolved_action="review")
                env = parse_request(payload(event, **fields), CONF, NOW)
                self.assertEqual(permit(env), event != "resume")
                final_state = "CLOSED" if event == "complete" else "OPEN"
                server, result = fake_execute(env, state=final_state,
                                              reason="COMPLETED" if event == "complete" else None)
                self.assertEqual(result.status, "UPDATED")
                self.assertEqual(server.values["status"], "status_done" if event == "complete" else "status_in_progress")
                self.assertEqual(server.values["action"], "action_" + event if event in ("review", "verification", "decision") else None)
                self.assertEqual(server.values["next_step"], None if event == "complete" else ProjectAPI(server).config.next_steps[event])
                self.assertEqual(server.values["category"], "category_task")
                self.assertEqual(server.values["target"], "target_now")
                self.assertNotIn("target", {key for key, _ in server.writes})
                self.assertNotIn("category", {key for key, _ in server.writes})

    def test_resolution_and_complete_eligibility(self):
        with self.assertRaises(IngressError):
            parse_request(payload("resume", expected_action="review",
                                  expected_next_step_code="review"), CONF, NOW)
        explicit = parse_request(payload("resume", expected_action="review",
                                  expected_next_step_code="review", resolved_action="review"), CONF, NOW)
        self.assertFalse(permit(explicit))
        for kind, state, reason, valid in (("issue", "CLOSED", "COMPLETED", True),
                                          ("issue", "CLOSED", "NOT_PLANNED", False),
                                          ("pr", "MERGED", None, True),
                                          ("pr", "CLOSED", None, False)):
            with self.subTest(kind=kind, state=state, reason=reason):
                env = parse_request(payload("complete", kind=kind), CONF, NOW)
                if valid:
                    _, result = fake_execute(env, state=state, reason=reason)
                    self.assertEqual(result.status, "UPDATED")
                else:
                    with self.assertRaisesRegex(ProjectError, "CONTENT_NOT_COMPLETED"):
                        fake_execute(env, state=state, reason=reason)

    def test_no_unknown_and_no_unapproved_scope(self):
        for event in ("setup", "handoff", "reopen", "candidate"):
            with self.subTest(event=event), self.assertRaises(IngressError):
                parse_request(payload(event), CONF, NOW)
        for fields in (dict(expected_status="unknown"), dict(expected_next_step_code=""),
                       dict(register="theme"), dict(expected_category="private"),
                       dict(expected_item_revision=STAMP), dict(resolved_action="review")):
            with self.subTest(fields=fields), self.assertRaises(IngressError):
                parse_request(payload("working", **fields), CONF, NOW)
        env = parse_request(payload("working"), CONF, NOW)
        self.assertFalse(permit(env, expiration=NOW.strftime("%Y-%m-%dT%H:%M:%SZ")))
        with self.assertRaisesRegex(ProjectError, "NOT_REGISTERED"):
            fake_execute(env, registered=False)

    def test_dryrun_no_write_is_not_terminal_apply(self):
        env = parse_request(payload("working", expected_status="todo", expected_next_step_code="clear",
                                    apply=False), CONF, NOW)
        server, result = fake_execute(env)
        self.assertEqual(result.status, "DRY_RUN_CHANGE")
        self.assertEqual(server.writes, [])
        self.assertEqual(server.values["status"], "status_todo")

    def test_existing_noop_does_not_prove_all_expectations(self):
        # P3's actual no-op shortcut permits mismatch on preserved category.
        # L2 therefore requires independent all-field evidence even if a
        # preceding request were to return succeeded/UNCHANGED.
        env = parse_request(payload("working", expected_category="theme"), CONF, NOW)
        server = FakeGitHub()
        server.registered = True
        server.raw_content = content(revision=STAMP)
        server.values.update(status="status_in_progress", category="category_task",
                             action=None, next_step=ProjectAPI(server).config.next_steps["working"])
        result = execute(ProjectAPI(server), env.request)
        self.assertEqual(result.status, "UNCHANGED")
        self.assertEqual(server.writes, [])
        self.assertEqual(checklist("verification", facts_verified=False), "MANUAL")


    def test_current_private_revision_guard_keeps_equal_second_rejection(self):
        env = parse_request(payload("working"), CONF, NOW)
        server = FakeGitHub()
        server.registered = True
        server.raw_content = content(revision=STAMP)
        api = ProjectAPI(server)
        server.item_revision = STAMP
        with self.assertRaisesRegex(ProjectError, "STALE_PRIVATE_ITEM_REVISION"):
            bind_private_item_revision(api, env.request, env.created_at)
        self.assertEqual(server.writes, [])
        server.item_revision = (env.created_at - timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.assertEqual(bind_private_item_revision(api, env.request, env.created_at).expected_item_revision,
                         server.item_revision)
        self.assertEqual(server.writes, [])

    def test_clear_owner_action_standing_scope_and_individual_replacement(self):
        resume = parse_request(payload("resume"), CONF, NOW)
        self.assertTrue(permit(resume))
        replace_owner = parse_request(payload("verification", expected_action="review",
                                              expected_next_step_code="review",
                                              resolved_action="review"), CONF, NOW)
        self.assertFalse(permit(replace_owner))
        replace_owner = parse_request(payload("verification", expected_action="review",
                                              expected_next_step_code="review",
                                              resolved_action="review",
                                              authorization="individual"), CONF, NOW)
        server, result = fake_execute(replace_owner)
        self.assertEqual(result.status, "UPDATED")
        self.assertEqual(server.values["action"], "action_verification")
        for next_step in ("review", "decision", "setup", "verification"):
            env = parse_request(payload("complete", expected_next_step_code=next_step), CONF, NOW)
            self.assertFalse(permit(env))
