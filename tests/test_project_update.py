import unittest
from dataclasses import replace
from unittest.mock import Mock, patch

from tools.project_api import ProjectAPI, ProjectError, load_config
from tools.project_update import Request, execute, main
from test_project_api import FakeGitHub, content, project_event

REV = "2026-12-27T00:00:01Z"


class UpdateTest(unittest.TestCase):
    def setUp(self):
        self.fake = FakeGitHub()
        self.api = ProjectAPI(self.fake)
        self.cfg = self.api.config

    def request(self, **kw):
        defaults = dict(repository="dj-kata/sdvx_helper", number=7, kind="issue",
                        event="working", expected_revision=REV, expected_status="todo",
                        expected_action="clear", expected_next_step_code="clear",
                        next_step_code="working", apply=True)
        defaults.update(kw)
        return Request(**defaults)

    def existing(self, **values):
        self.fake.registered = True
        self.fake.values.update(status="status_todo", category="category_task", target="target_now",
                                **values)

    def test_new_registration_dry_run_and_idempotent_apply(self):
        req = self.request(register="theme", expected_category="clear")
        dry = execute(self.api, replace(req, apply=False))
        self.assertEqual(dry.status, "DRY_RUN_REGISTRATION")
        self.assertEqual(self.fake.writes, [])
        result = execute(self.api, req)
        self.assertEqual(result.status, "UPDATED")
        self.assertEqual(self.fake.values["category"], "category_theme")
        self.assertEqual(self.fake.values["status"], "status_in_progress")
        self.assertEqual(self.fake.values["next_step"], self.cfg.next_steps["working"])
        self.assertEqual(execute(self.api, req).status, "UNCHANGED")
        self.assertEqual(self.fake.writes.count(("add",)), 1)

    def test_registered_update_dry_run_and_target_preserved(self):
        self.existing()
        req = self.request()
        self.assertEqual(execute(self.api, replace(req, apply=False)).status, "DRY_RUN_CHANGE")
        self.assertFalse(self.fake.writes)
        self.assertEqual(execute(self.api, req).mutation_count, 2)
        self.assertEqual(self.fake.values["target"], "target_now")
        self.assertEqual(self.fake.values["category"], "category_task")
        self.assertNotIn("target", [x[0] for x in self.fake.writes])

    def test_dry_run_rejects_missing_apply_preconditions(self):
        self.existing()
        for field, code in (("expected_status", "EXPECTED_FIELDS_REQUIRED"),
                            ("expected_next_step_code", "EXPECTED_FIELDS_REQUIRED"),
                            ("expected_revision", "EXPECTED_REVISION_REQUIRED")):
            for apply in (False, True):
                with self.subTest(field=field, apply=apply):
                    with self.assertRaisesRegex(ProjectError, code):
                        execute(self.api, self.request(apply=apply, **{field: None}))
                    self.assertFalse(self.fake.writes)

    def test_dry_run_missing_expected_action_is_not_a_valid_plan(self):
        self.existing()
        for apply in (False, True):
            with self.subTest(apply=apply), self.assertRaisesRegex(
                    ProjectError, "EXPECTED_FIELDS_REQUIRED"):
                execute(self.api, self.request(event="review", next_step_code="review",
                                               expected_action=None, apply=apply))
        self.assertFalse(self.fake.writes)

    def test_owner_action_rejects_unmatched_guidance_before_writes(self):
        self.existing()
        for event in ("review", "verification", "decision", "setup"):
            for code in ("working", "review", "verification", "decision", "setup", "clear"):
                if code == event:
                    continue
                for apply in (False, True):
                    with self.subTest(event=event, code=code, apply=apply):
                        with self.assertRaisesRegex(ProjectError, "OWNER_ACTION_NEXT_STEP_MISMATCH"):
                            execute(self.api, self.request(event=event, next_step_code=code,
                                                           apply=apply))
                    self.assertFalse(self.fake.writes)

    def test_owner_action_registration_rejects_contradiction_before_add(self):
        self.fake.raw_content = content(parent=True)
        for apply in (False, True):
            with self.subTest(apply=apply), self.assertRaisesRegex(
                    ProjectError, "OWNER_ACTION_NEXT_STEP_MISMATCH"):
                execute(self.api, self.request(register="owner_action", event="review",
                                               next_step_code="working", apply=apply))
        self.assertFalse(self.fake.writes)

    def test_owner_action_preserves_manual_guidance_but_refuses_known_mismatch(self):
        self.existing(action="action_review", next_step=self.cfg.next_steps["setup"])
        req = self.request(event="review", next_step_code=None, expected_action="review",
                           expected_next_step_code=None)
        for apply in (False, True):
            with self.subTest(apply=apply), self.assertRaisesRegex(
                    ProjectError, "OWNER_ACTION_NEXT_STEP_MISMATCH"):
                execute(self.api, replace(req, apply=apply))
        self.assertFalse(self.fake.writes)
        self.fake.values["next_step"] = "private manual guidance"
        self.assertEqual(execute(self.api, replace(req, apply=False)).status, "DRY_RUN_CHANGE")
        self.assertEqual(execute(self.api, req).status, "UPDATED")
        self.assertEqual(self.fake.values["next_step"], "private manual guidance")

    def test_r5_unregistered_resolution_request_never_adds(self):
        # Exact review repro: this request expects an existing review action
        # and therefore cannot constitute a fresh child-Issue registration.
        for apply in (False, True):
            with self.subTest(apply=apply):
                fake = FakeGitHub()
                fake.raw_content = content(parent=True)
                api = ProjectAPI(fake)
                req = self.request(register="owner_action", event="review",
                    next_step_code="review", resolved_action="verification",
                    expected_action="verification", expected_next_step_code="verification",
                    apply=apply)
                with self.assertRaisesRegex(ProjectError, "NEW_REGISTRATION_RESOLUTION_INVALID"):
                    execute(api, req)
                self.assertEqual(fake.writes, [])
                self.assertFalse(fake.registered)

    def test_r5_absent_item_with_noninitial_expectations_never_adds(self):
        for key, value in (
            ("expected_status", "in_progress"), ("expected_status", "done"),
            ("expected_category", "task"), ("expected_category", "theme"),
            ("expected_action", "verification"), ("expected_next_step_code", "working"),
        ):
            for apply in (False, True):
                with self.subTest(key=key, value=value, apply=apply):
                    fake = FakeGitHub()
                    req = self.request(register="theme", apply=apply, **{key: value})
                    with self.assertRaisesRegex(ProjectError, "NEW_REGISTRATION_EXPECTATION_INVALID"):
                        execute(ProjectAPI(fake), req)
                    self.assertEqual(fake.writes, [])
                    self.assertFalse(fake.registered)

    def test_r5_removed_item_cannot_be_readded_by_stale_recovery(self):
        req = self.request(register="theme", expected_category="clear")
        for apply in (False, True):
            for case in ("retry_partial", "item_revision", "existing_expectation"):
                with self.subTest(apply=apply, case=case):
                    fake = FakeGitHub()
                    api = ProjectAPI(fake)
                    execute(api, req)
                    self.assertEqual(fake.writes.count(("add",)), 1)
                    old_revision = fake.item_revision
                    fake.registered = False
                    fake.values = {key: None for key in fake.values}
                    fake.writes.clear()
                    recovery = {
                        "retry_partial": replace(req, retry_partial=True, apply=apply),
                        "item_revision": replace(req, expected_item_revision=old_revision, apply=apply),
                        "existing_expectation": replace(req, expected_status="in_progress",
                                                        expected_category="theme", apply=apply),
                    }[case]
                    with self.assertRaises(ProjectError):
                        execute(api, recovery)
                    self.assertEqual(fake.writes, [])
                    self.assertFalse(fake.registered)

    def test_r5_fresh_registration_allows_absence_defaults_and_replay(self):
        for expected_status in (None, "clear", "todo"):
            for default_status in (None, "status_todo"):
                with self.subTest(expected_status=expected_status, default_status=default_status):
                    fake = FakeGitHub()
                    fake.raw_content = content(parent=True)
                    fake.add_default_status = default_status
                    api = ProjectAPI(fake)
                    req = self.request(register="owner_action", event="review",
                        next_step_code="review", expected_status=expected_status,
                        expected_category="clear", expected_action="clear",
                        expected_next_step_code="clear")
                    self.assertEqual(execute(api, replace(req, apply=False)).status,
                                     "DRY_RUN_REGISTRATION")
                    self.assertEqual(fake.writes, [])
                    self.assertEqual(execute(api, req).status, "UPDATED")
                    self.assertEqual(execute(api, req).status, "UNCHANGED")
                    self.assertEqual(fake.writes.count(("add",)), 1)

    def test_r5_fresh_registration_without_field_expectations(self):
        self.fake.raw_content = content(parent=True)
        req = self.request(register="owner_action", event="review", next_step_code="review",
            expected_category=None, expected_action=None, expected_status=None,
            expected_next_step_code=None)
        self.assertEqual(execute(self.api, replace(req, apply=False)).status,
                         "DRY_RUN_REGISTRATION")
        self.assertEqual(self.fake.writes, [])
        self.assertEqual(execute(self.api, req).status, "UPDATED")
        self.assertEqual(execute(self.api, req).status, "UNCHANGED")
        self.assertEqual(self.fake.writes.count(("add",)), 1)

    def test_r5_after_add_external_values_even_exact_desired_are_not_fresh_defaults(self):
        self.fake.raw_content = content(parent=True)
        # A custom workflow or manual change after add is not proof that
        # this request initialized a fresh item, even if all desired fields
        # happen to match. No subsequent field mutation is allowed.
        def external_change(fake, variables):
            if not variables["cursor"]:
                fake.values.update(status="status_in_progress", category="category_task",
                                   action="action_review", next_step=self.cfg.next_steps["review"])
        self.fake.read_hook = external_change
        req = self.request(register="owner_action", event="review", next_step_code="review")
        with self.assertRaisesRegex(ProjectError, "PARTIAL_OR_UNCERTAIN"):
            execute(self.api, req)
        self.assertEqual(self.fake.writes, [("add",)])

    def test_r5_history_blocks_fresh_shaped_replay_after_manual_removal(self):
        for apply in (False, True):
            with self.subTest(apply=apply):
                fake = FakeGitHub()
                api = ProjectAPI(fake)
                req = self.request(register="theme", expected_category="clear")
                execute(api, req)
                fake.registered = False
                fake.values = {key: None for key in fake.values}
                fake.history.append(project_event(event_id="MANUAL_REMOVAL"))
                fake.writes.clear()
                with self.assertRaisesRegex(ProjectError, "REGISTRATION_HISTORY_EXISTS"):
                    execute(api, replace(req, apply=apply))
                self.assertEqual(fake.writes, [])
                self.assertFalse(fake.registered)

    def test_r5_history_rejects_known_target_even_on_later_page(self):
        for kind in ("issue", "pr"):
            for event in ("AddedToProjectV2Event", "RemovedFromProjectV2Event"):
                for apply in (False, True):
                    with self.subTest(kind=kind, event=event, apply=apply):
                        fake = FakeGitHub()
                        fake.raw_content = content(kind, parent=(kind == "issue"))
                        fake.history = [project_event(project_id="OTHER", event_id="E1"),
                                        project_event(event, event_id="E2")]
                        req = self.request(register="owner_action", kind=kind, event="review",
                                           next_step_code="review", apply=apply)
                        with self.assertRaisesRegex(ProjectError, "REGISTRATION_HISTORY_EXISTS"):
                            execute(ProjectAPI(fake), req)
                        self.assertEqual(fake.writes, [])
                        self.assertFalse(fake.registered)

    def test_r5_history_allows_only_proven_other_projects_and_rechecks_before_add(self):
        for kind in ("issue", "pr"):
            fake = FakeGitHub()
            fake.raw_content = content(kind, parent=(kind == "issue"))
            fake.history = [project_event(project_id="OTHER", event_id="E1"),
                            project_event("AddedToProjectV2Event", project_id="OTHER2", event_id="E2")]
            req = self.request(register="owner_action", kind=kind, event="review",
                               next_step_code="review", apply=False)
            self.assertEqual(execute(ProjectAPI(fake), req).status, "DRY_RUN_REGISTRATION")
            self.assertEqual(fake.writes, [])
            self.assertEqual(sum(c[0]=="RegistrationHistory" for c in fake.calls), 2)
            fake.calls.clear()
            self.assertEqual(execute(ProjectAPI(fake), replace(req, apply=True)).status, "UPDATED")
            self.assertEqual(sum(c[0]=="RegistrationHistory" for c in fake.calls), 4)
            fake.calls.clear()
            self.assertEqual(execute(ProjectAPI(fake), replace(req, apply=True)).status, "UNCHANGED")
            self.assertFalse(any(c[0]=="RegistrationHistory" for c in fake.calls))

    def test_r5_history_ambiguous_and_malformed_events_fail_closed(self):
        invalid = (
            [None],
            [project_event(project_id=None)],
            [project_event(project_id="")],
            [project_event("UnexpectedEvent", project_id="OTHER")],
            [project_event(project_id="OTHER", created_at="not a timestamp")],
            [project_event(project_id="OTHER", event_id="")],
            [project_event(project_id="OTHER"), project_event(project_id="OTHER")],
        )
        for nodes in invalid:
            for apply in (False, True):
                with self.subTest(nodes=nodes, apply=apply):
                    fake = FakeGitHub()
                    fake.history = nodes
                    with self.assertRaises(ProjectError):
                        execute(ProjectAPI(fake), self.request(register="theme", apply=apply))
                    self.assertEqual(fake.writes, [])

    def test_r5_history_detects_timeline_change_in_pagination_and_before_mutation(self):
        # A mutation or removal can appear after the preview or during the
        # paginated scan. Do not add after either kind of changed evidence.
        fake = FakeGitHub()
        fake.history = [project_event(project_id="OTHER", event_id="E1"),
                        project_event(project_id="OTHER", event_id="E2")]
        def changed(fake, variables):
            if variables["cursor"] is not None:
                fake.history_revision = "2026-12-27T00:00:02Z"
        fake.history_hook = changed
        with self.assertRaises(ProjectError):
            execute(ProjectAPI(fake), self.request(register="theme"))
        self.assertEqual(fake.writes, [])
        fake = FakeGitHub()
        scans = 0
        def removed(fake, variables):
            nonlocal scans
            if variables["cursor"] is None:
                scans += 1
                if scans == 2:
                    fake.history.append(project_event())
        fake.history_hook = removed
        with self.assertRaisesRegex(ProjectError, "REGISTRATION_HISTORY_EXISTS"):
            execute(ProjectAPI(fake), self.request(register="theme"))
        self.assertEqual(scans, 2)
        self.assertEqual(fake.writes, [])

    def test_r5_history_query_error_and_invalid_pagination_prevent_add(self):
        for mode in (False, True):
            for malformed in ("api_error", "missing_cursor", "null_cursor",
                              "repeated_cursor", "missing_timeline_revision"):
                with self.subTest(apply=mode, malformed=malformed):
                    fake = FakeGitHub()
                    fake.history = [project_event(project_id="OTHER", event_id=f"E{i}")
                                    for i in (1, 2, 3)]
                    original = fake.call
                    def broken(query, variables, *, mutation=False):
                        if query.startswith("query RegistrationHistory") and malformed == "api_error":
                            raise ProjectError("API_PERMISSION_OR_TOKEN", 3)
                        result = original(query, variables, mutation=mutation)
                        if query.startswith("query RegistrationHistory"):
                            history = result["node"]["issueHistory"]
                            if malformed == "missing_cursor":
                                del history["pageInfo"]["endCursor"]
                            elif malformed == "null_cursor":
                                history["pageInfo"]["endCursor"] = None
                            elif malformed == "repeated_cursor":
                                history["pageInfo"]["endCursor"] = "1"
                            elif malformed == "missing_timeline_revision":
                                history.pop("updatedAt")
                        return result
                    with patch.object(fake, "call", side_effect=broken):
                        with self.assertRaises(ProjectError):
                            execute(ProjectAPI(fake), self.request(register="theme", apply=mode))
                    self.assertEqual(fake.writes, [])
                    self.assertFalse(fake.registered)

    def test_unset_and_clear_distinct(self):
        self.existing(next_step=self.cfg.next_steps["candidate"])
        execute(self.api, self.request(next_step_code=None, expected_next_step_code=None))
        self.assertEqual(self.fake.values["next_step"], self.cfg.next_steps["candidate"])
        execute(self.api, self.request(next_step_code="clear", expected_status="in_progress",
                                       expected_next_step_code="candidate"))
        self.assertIsNone(self.fake.values["next_step"])
        self.assertIn(("next_step", None), self.fake.writes)

    def test_explicit_registration_kind_and_parent(self):
        for raw, register, event in (
            (content(parent=True), "theme", "working"),
            (content("pr"), "theme", "working"),
            (content(), "owner_action", "review"),
            (content(parent=True), "owner_action", "working"),
        ):
            self.fake.raw_content = raw
            with self.assertRaises(ProjectError):
                execute(self.api, self.request(kind="pr" if raw["__typename"] == "PullRequest" else "issue",
                    register=register, event=event, next_step_code="review"))
        self.assertFalse(self.fake.writes)
        self.fake.raw_content = content(parent=True)
        execute(self.api, self.request(register="owner_action", event="review",
                                      next_step_code="review", expected_category="clear"))
        self.assertEqual(self.fake.values["category"], "category_task")
        self.assertEqual(self.fake.values["action"], "action_review")

    def test_no_registration_without_explicit_reason_or_category_only(self):
        for category in (None, "theme"):
            with self.assertRaisesRegex(ProjectError, "NOT_REGISTERED"):
                execute(self.api, self.request(category=category))
        self.assertFalse(self.fake.writes)

    def test_required_owner_action_guidance_validated_before_add(self):
        self.fake.raw_content = content(parent=True)
        with self.assertRaisesRegex(ProjectError, "OWNER_ACTION_REQUIRES_NEXT_STEP"):
            execute(self.api, self.request(register="owner_action", event="review", next_step_code=None))
        self.assertFalse(self.fake.writes)

    def test_clear_requires_specific_resolution(self):
        self.existing(action="action_review", next_step=self.cfg.next_steps["review"])
        req = self.request(event="resume", next_step_code="resume", expected_action="review",
                           expected_next_step_code="review", resolved_action="setup")
        with self.assertRaisesRegex(ProjectError, "OWNER_ACTION_NOT_RESOLVED"):
            execute(self.api, req)
        self.assertFalse(self.fake.writes)
        execute(self.api, replace(req, resolved_action="review"))
        self.assertIsNone(self.fake.values["action"])
        self.assertEqual(self.fake.values["next_step"], self.cfg.next_steps["resume"])

    def test_pending_action_not_erased_or_overwritten(self):
        self.existing(action="action_review", next_step=self.cfg.next_steps["review"])
        req = self.request(event="working", next_step_code="working", expected_action="review",
                           expected_next_step_code="review")
        with self.assertRaisesRegex(ProjectError, "OWNER_ACTION_PENDING"):
            execute(self.api, req)
        with self.assertRaisesRegex(ProjectError, "OWNER_ACTION_NOT_RESOLVED"):
            execute(self.api, replace(req, event="verification", next_step_code="verification"))
        self.assertFalse(self.fake.writes)
        execute(self.api, replace(req, event="verification", next_step_code="verification",
                                  resolved_action="review"))
        self.assertEqual(self.fake.values["action"], "action_verification")

    def test_manual_next_step_unknown_not_overwritten(self):
        self.existing(next_step="private-only manual text")
        with self.assertRaisesRegex(ProjectError, "STALE_PROJECT_FIELDS"):
            execute(self.api, self.request())
        self.assertFalse(self.fake.writes)
        # An unrelated status update leaves manual text untouched.
        execute(self.api, self.request(next_step_code=None, expected_next_step_code=None))
        self.assertEqual(self.fake.values["next_step"], "private-only manual text")

    def test_terminal_completed_vs_not_planned_merged_vs_closed(self):
        for raw in (content(state="OPEN"), content(state="CLOSED", reason="NOT_PLANNED"),
                    content("pr", state="CLOSED")):
            self.fake.raw_content = raw
            with self.assertRaisesRegex(ProjectError, "CONTENT_NOT_COMPLETED"):
                execute(self.api, self.request(event="complete", next_step_code=None,
                    kind="pr" if raw["__typename"] == "PullRequest" else "issue"))
        self.fake.raw_content = content(state="CLOSED", reason="COMPLETED")
        self.existing(next_step=self.cfg.next_steps["working"])
        result = execute(self.api, self.request(event="complete", next_step_code=None,
                                               expected_next_step_code="working"))
        self.assertEqual(result.status, "UPDATED")
        self.assertEqual(self.fake.values["status"], "status_done")
        self.assertIsNone(self.fake.values["next_step"])
        self.assertEqual(self.fake.writes[-1], ("status", "status_done"))
        self.fake.raw_content = content("pr", state="MERGED")
        self.fake.values["status"] = "status_todo"
        execute(self.api, self.request(kind="pr", event="complete", next_step_code=None))
        self.assertEqual(self.fake.values["status"], "status_done")

    def test_stale_done_and_proven_reopen(self):
        self.existing()
        self.fake.values["status"] = "status_done"
        with self.assertRaisesRegex(ProjectError, "DONE_ITEM_GUARD"):
            execute(self.api, self.request(expected_status="done"))
        req = self.request(event="reopen", next_step_code=None, expected_status="done")
        with self.assertRaisesRegex(ProjectError, "REOPEN_NOT_PROVEN"):
            execute(self.api, req)
        self.fake.raw_content = content(reopened=self.fake.item_revision)
        with self.assertRaisesRegex(ProjectError, "REOPEN_NOT_PROVEN"):
            execute(self.api, req)
        self.fake.raw_content = content(reopened=REV)
        result = execute(self.api, req)
        self.assertEqual(result.status, "UPDATED")
        self.assertEqual(execute(self.api, req).status, "UNCHANGED")

    def test_stale_content_item_and_missing_expected_values(self):
        self.existing()
        cases = (
            self.request(expected_revision="2026-12-27T00:00:00Z"),
            self.request(expected_item_revision="2026-12-26T00:00:00Z"),
            self.request(expected_revision=None),
            self.request(expected_status=None),
            self.request(expected_next_step_code=None),
        )
        for req in cases:
            with self.subTest(req=req):
                with self.assertRaises(ProjectError):
                    execute(self.api, req)
        self.assertFalse(self.fake.writes)

    def test_competing_manual_change_detected_before_write(self):
        self.existing()
        reads = 0
        def hook(fake, variables):
            nonlocal reads
            if not variables["cursor"]:
                reads += 1
                if reads == 2:
                    fake.values["target"] = "target_candidate"
                    fake.item_revision = "2026-12-27T00:03:00Z"
        self.fake.read_hook = hook
        with self.assertRaisesRegex(ProjectError, "PROJECT_ITEM_CONFLICT"):
            execute(self.api, self.request())
        self.assertFalse(self.fake.writes)

    def test_competing_manual_change_after_write_detected(self):
        self.existing()
        self.fake.mutate_hook = lambda fake, key: fake.values.update(action="action_setup")
        with self.assertRaisesRegex(ProjectError, "PARTIAL_OR_UNCERTAIN"):
            execute(self.api, self.request())
        self.assertEqual(len(self.fake.writes), 1)
        self.assertEqual(self.fake.values["status"], "status_todo")
        self.assertEqual(self.fake.values["action"], "action_setup")

    def test_partial_failure_and_explicit_retry(self):
        self.existing()
        self.fake.fail_write_number = 2
        req = self.request()
        with self.assertRaisesRegex(ProjectError, "PARTIAL_OR_UNCERTAIN"):
            execute(self.api, req)
        self.assertEqual(self.fake.values["next_step"], self.cfg.next_steps["working"])
        self.assertEqual(self.fake.values["status"], "status_todo")
        self.fake.fail_write_number = None
        with self.assertRaisesRegex(ProjectError, "STALE_PROJECT_FIELDS"):
            execute(self.api, req)
        writes = len(self.fake.writes)
        result = execute(self.api, replace(req, retry_partial=True))
        self.assertEqual(result.status, "UPDATED")
        self.assertEqual(len(self.fake.writes), writes + 1)
        self.assertEqual(self.fake.writes[-1], ("status", "status_in_progress"))

    def test_uncertain_write_then_no_duplicate(self):
        self.existing()
        self.fake.fail_write_number = 2
        self.fake.fail_after_write = True
        req = self.request()
        with self.assertRaisesRegex(ProjectError, "PARTIAL_OR_UNCERTAIN"):
            execute(self.api, req)
        writes = len(self.fake.writes)
        self.assertEqual(execute(self.api, req).status, "UNCHANGED")
        self.assertEqual(len(self.fake.writes), writes)

    def test_registration_uncertainty_retry_no_duplicate(self):
        self.fake.omit_registration = True
        req = self.request(register="theme", expected_category="clear", expected_status="todo")
        with self.assertRaisesRegex(ProjectError, "PARTIAL_OR_UNCERTAIN"):
            execute(self.api, req)
        self.assertEqual(self.fake.writes, [("add",)])
        self.fake.omit_registration = False
        result = execute(self.api, replace(req, retry_partial=True))
        self.assertEqual(result.status, "UPDATED")
        self.assertEqual(self.fake.writes.count(("add",)), 1)

    def test_content_revision_changes_between_plan_and_mutation(self):
        self.existing()
        calls = 0
        def hook(fake):
            nonlocal calls
            calls += 1
            if calls == 2:
                fake.raw_content = content(revision="2026-12-27T00:09:00Z")
        self.fake.content_hook = hook
        with self.assertRaisesRegex(ProjectError, "STALE_CONTENT_REVISION"):
            execute(self.api, self.request())
        self.assertFalse(self.fake.writes)

    def test_schema_change_before_update(self):
        self.existing()
        reads = 0
        def hook(fake, variables):
            nonlocal reads
            if reads == 0:
                fake.fields[0]["id"] = "REPLACED_FIELD"
            reads += 1
        self.fake.read_hook = hook
        with self.assertRaisesRegex(ProjectError, "PROJECT_SCHEMA_CHANGED"):
            execute(self.api, self.request())
        self.assertFalse(self.fake.writes)


class CLITest(unittest.TestCase):
    def args(self):
        return ["--repository", "dj-kata/sdvx_helper", "--number", "7", "--kind", "issue",
                "--event", "working", "--register", "theme", "--expected-revision", REV]

    def test_default_dry_run_neutral_output(self):
        f = FakeGitHub()
        out = []
        self.assertEqual(main(self.args(), client_factory=lambda:f, output=out.append), 0)
        self.assertEqual(out, ["DRY_RUN_COMPLETED"])
        self.assertFalse(f.writes)

    def test_invalid_inputs_and_secret_not_echoed(self):
        factory = Mock(side_effect=AssertionError("private token"))
        for args in (self.args() + ["--number", "raw-secret-value"],
                     self.args()[:-2] + ["--apply"],
                     self.args()[:-2],
                     self.args() + ["--next-step-code", "private-only manual text"],
                     self.args() + ["--repository", "user/private"],
                     self.args() + ["--invalid", "private token"]):
            out = []
            self.assertEqual(main(args, client_factory=factory, output=out.append), 2)
            self.assertEqual(out, ["INPUT_OR_CONFIGURATION_INVALID"])
        factory.assert_not_called()

    def test_cli_owner_action_code_mismatch_is_rejected_before_factory(self):
        factory = Mock(side_effect=AssertionError("unexpected API access"))
        for apply in ([], ["--apply"]):
            out = []
            args = self.args() + ["--event", "verification", "--next-step-code", "review"] + apply
            self.assertEqual(main(args, client_factory=factory, output=out.append), 2)
            self.assertEqual(out, ["INPUT_OR_CONFIGURATION_INVALID"])
        factory.assert_not_called()

    def test_r5_cli_refuses_absent_existing_action_without_mutation(self):
        for mode in ([], ["--apply"]):
            fake = FakeGitHub()
            fake.raw_content = content(parent=True)
            out = []
            args = self.args() + ["--register", "owner_action", "--event", "review",
                                  "--next-step-code", "review", "--resolved-action", "verification",
                                  "--expected-action", "verification",
                                  "--expected-next-step-code", "verification"] + mode
            self.assertEqual(main(args, client_factory=lambda: fake, output=out.append), 4)
            self.assertEqual(out, ["UPDATE_BLOCKED"])
            self.assertFalse(fake.writes)

    def test_private_conflicts_and_unexpected_errors_neutral(self):
        f = FakeGitHub()
        out = []
        f.registered = True
        f.values.update(status="status_todo", next_step="manual SECRET")
        args = self.args() + ["--apply", "--expected-status", "todo",
                              "--expected-category", "clear", "--expected-next-step-code", "clear",
                              "--next-step-code", "working"]
        self.assertNotEqual(main(args, client_factory=lambda:f, output=out.append), 0)
        self.assertEqual(out, ["UPDATE_BLOCKED"])
        out.clear()
        self.assertEqual(main(self.args(), client_factory=Mock(side_effect=RuntimeError("SECRET")),
                              output=out.append), 1)
        self.assertEqual(out, ["UNEXPECTED_FAILURE"])


if __name__ == "__main__":
    unittest.main()
