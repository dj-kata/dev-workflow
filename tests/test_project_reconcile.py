"""Reconciliation policy using generated snapshots, no Project or secrets."""
from dataclasses import replace
from datetime import datetime, timezone
import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tools import project_reconcile as reconcile_tool
from tools.project_reconcile import Snapshot, plan, instant
from tools.project_api import Field, Item, ProjectError, ProjectSchema, Registered
from tools.project_update import execute


NOW = datetime(2026, 1, 25, tzinfo=timezone.utc)
OLD = "2026-01-01T00:00:00Z"
NEW = "2026-01-24T00:00:00Z"


def sample(n=1, **changes):
    base = Snapshot(str(n), "example/repo", n, "issue", "OPEN", None,
                    "in_progress", None, None, OLD, OLD)
    return replace(base, **changes)


def planned(*items):
    return plan(items, now=NOW)


def codes(result):
    return {code for code, _ in result.findings}


class PolicyTests(unittest.TestCase):
    def test_only_verified_merge_and_completed_are_terminal(self):
        complete = sample(1, state="CLOSED", state_reason="COMPLETED")
        merged = sample(2, kind="pr", state="MERGED", merged=True, next_step="working")
        unmerged = sample(3, kind="pr", state="CLOSED")
        not_planned = sample(4, state="CLOSED", state_reason="NOT_PLANNED")
        wrong_merge = sample(5, kind="pr", state="MERGED", merged=False)
        unknown = sample(6, state="CLOSED", state_reason=None)
        result = planned(complete, merged, unmerged, not_planned, wrong_merge, unknown)
        self.assertEqual([(repair.snapshot.number, repair.event) for repair in result.repairs],
                         [(1, "complete"), (2, "complete")])
        self.assertTrue({"closed_unmerged", "not_planned", "unknown_content_state",
                         "unknown_closed_reason"} <= codes(result))

    def test_completion_clears_only_verified_unneeded_automation_step(self):
        completed = sample(state="CLOSED", state_reason="COMPLETED", status="done")
        repair = planned(replace(completed, next_step="working"))
        self.assertEqual(len(repair.repairs), 1)
        # Existing owner requirement or hand-written next step is ambiguous.
        for fields in (dict(action="review", next_step="review"),
                       dict(action="verification", next_step=None),
                       dict(next_step="unknown"),
                       dict(next_step="setup"),
                       dict(action="unknown"),
                       dict(status="unknown"),
                       dict(category="unknown"), dict(target="unknown")):
            with self.subTest(fields=fields):
                result = planned(replace(completed, **fields))
                self.assertEqual(result.repairs, ())
                self.assertTrue(result.findings)
        self.assertEqual(planned(completed).findings, ())

    def test_reopen_requires_positive_newer_event_and_no_competing_owner_field(self):
        reopened = sample(status="done", reopened_at=NEW)
        self.assertEqual([r.event for r in planned(reopened).repairs], ["reopen"])
        for state in (replace(reopened, reopened_at=None),
                      replace(reopened, reopened_at=OLD),
                      replace(reopened, revision=NEW),
                      replace(reopened, next_step="working"),
                      replace(reopened, action="review")):
            with self.subTest():
                result = planned(state)
                self.assertFalse(result.repairs)
                self.assertIn("reopen_not_proven", codes(result))

    def test_parent_and_stale_and_owner_missing_are_detection_only(self):
        parent = sample(child_total=3, child_completed=3, action="decision")
        child = sample(2, parent_content_id=parent.content_id)
        orphan = sample(3, parent_content_id="missing")
        fresh = sample(4, content_updated_at=NEW)
        result = planned(parent, child, orphan, fresh)
        self.assertFalse(result.repairs)
        self.assertIn("parent_children_complete", codes(result))
        self.assertIn("owner_action_without_next_step", codes(result))
        self.assertEqual([item.number for code, item in result.findings if code == "stale_activity"],
                         [1, 2, 3])
        self.assertEqual([item.number for code, item in result.findings
                          if code == "unregistered_parent_candidate"], [3])

    def test_missing_or_bad_revision_is_not_mutation_authority(self):
        for value in ("", "invalid", "2026-01-01T00:00:00", None):
            with self.subTest(value=value):
                self.assertIsNone(instant(value))
                complete = sample(state="CLOSED", state_reason="COMPLETED", revision=value)
                self.assertFalse(planned(complete).repairs)
                self.assertIn("missing_revision", codes(planned(complete)))

    def test_duplicate_identity_rejects_instead_of_selecting_arbitrary_item(self):
        with self.assertRaisesRegex(ValueError, "ambiguous item identity"):
            planned(sample(), sample())

    def test_object_repr_contains_no_private_content(self):
        item = sample(repository="private-repo", content_id="private-node")
        result = planned(item)
        for value in (item, result, *result.repairs):
            self.assertNotIn("private-", repr(value))


class FakeAPI:
    """Deterministic P3 protocol double; never loads a real token or API."""
    def __init__(self):
        fields = {}
        for name, codes in {
            "status": ("todo", "in_progress", "done"),
            "category": ("theme", "task"),
            "action": ("review", "verification", "decision", "setup"),
            "target": ("now", "candidate"),
        }.items():
            fields[name] = Field("field-"+name, "SINGLE_SELECT",
                                 {code: "option-"+name+"-"+code for code in codes})
        fields["next_step"] = Field("field-text", "TEXT", {})
        self.config = SimpleNamespace(
            repositories=("example/repo",),
            next_steps={key: "template-"+key for key in (
                "candidate", "working", "review", "verification",
                "decision", "setup", "resume", "handoff")},
        )
        self.schema = ProjectSchema("private-project-id", fields)
        self.records = []
        self.values = {}
        self.events = []
        self.fail_page = False
        self.fail_read = None
        self.fail_write = None

    def seed(self, num, *, state="CLOSED", reason="COMPLETED", kind="issue",
             status="in_progress", action=None, step="working", category="task",
             target="now", archived=False, reopened_at=None):
        content = SimpleNamespace(
            id=f"private-content-{num}", repository="example/repo", number=num,
            kind=kind, revision=NEW, state=state, reason=reason,
            merged=state == "MERGED", complete=(state == "MERGED" or
                state == "CLOSED" and reason == "COMPLETED" and kind == "issue"),
            open=state == "OPEN", has_parent=False, subissues=0,
            completed_subissues=0, reopened_at=reopened_at, parent_content_id=None,
        )
        registered = Registered(f"private-item-{num}", content, archived)
        self.records.append(registered)
        selections = {
            "status": status, "category": category, "action": action,
            "target": target, "next_step": step,
        }
        values = {name: (None if code is None else self.config.next_steps.get(code, code)
                         if name == "next_step" else self.schema.fields[name].options.get(code, code))
                  for name, code in selections.items()}
        self.values[registered.id] = Item(registered.id, content.id, OLD, values)
        return registered

    def resolve(self):
        return self.schema

    def items(self, schema):
        yield from self.records
        if self.fail_page:
            raise ProjectError("API_PAGINATION_INVALID", 4)

    def content(self, repository, number, kind):
        return next(r.content for r in self.records if r.content and r.content.number == number)

    def find(self, schema, content):
        return next((r for r in self.records if r.content and r.content.id == content.id), None)

    def read_item(self, schema, registered):
        self.events.append(("read", registered.id))
        if self.fail_read == registered.id:
            raise ProjectError("API_PERMISSION", 3)
        return self.values[registered.id]

    def write_field(self, schema, item, key, value):
        self.events.append(("write", item.id, key))
        if key == self.fail_write:
            raise ProjectError("API_TEMPORARY_FAILURE")
        current = self.values[item.id]
        self.values[item.id] = replace(current, revision=NEW,
                                       values={**current.values, key: value})

    def add(self, *args):
        raise AssertionError("reconciliation must never register")


class IntegrationTests(unittest.TestCase):
    def test_dry_run_no_mutations_even_on_verified_completed_item(self):
        api = FakeAPI()
        api.seed(1)
        result = reconcile_tool.reconcile(api, now=NOW)
        self.assertEqual(result.candidates, 1)
        self.assertEqual(result.requested, 0)
        self.assertTrue(all(entry[0] == "read" for entry in api.events))

    def test_apply_passes_through_p3_and_preserves_owner_fields(self):
        api = FakeAPI()
        complete = api.seed(1)
        pending = api.seed(2, action="review", step="review")
        opened = api.seed(3, state="OPEN", status="done", step=None, reopened_at=NEW)
        skipped = api.seed(4, state="CLOSED", reason="NOT_PLANNED")
        manual = api.seed(5, step="private hand-written note")
        archived = api.seed(6, archived=True)
        untouched = {r.id: api.values[r.id] for r in (pending, skipped, manual, archived)}
        result = reconcile_tool.reconcile(api, apply=True, now=NOW)
        self.assertEqual((result.requested, result.confirmed, result.mutations, result.failed),
                         (2, 2, 3, False))
        for name, item in untouched.items():
            self.assertEqual(api.values[name], item)
        first = api.values[complete.id].values
        self.assertEqual(first["status"], api.schema.fields["status"].options["done"])
        self.assertIsNone(first["next_step"])
        self.assertEqual(first["target"], api.schema.fields["target"].options["now"])
        self.assertEqual(first["category"], api.schema.fields["category"].options["task"])
        self.assertEqual(api.values[opened.id].values["status"],
                         api.schema.fields["status"].options["in_progress"])
        writes = [event[2] for event in api.events if event[0] == "write"]
        self.assertEqual(writes, ["next_step", "status", "status"])
        before = len(writes)
        rerun = reconcile_tool.reconcile(api, apply=True, now=NOW)
        self.assertEqual(rerun.mutations, 0)
        self.assertEqual(len([e for e in api.events if e[0] == "write"]), before)

    def test_late_page_or_item_read_failure_prevents_entire_apply(self):
        for page in (False, True):
            with self.subTest(page=page):
                api = FakeAPI()
                api.seed(1)
                late = api.seed(2)
                if page:
                    api.fail_page = True
                else:
                    api.fail_read = late.id
                with self.assertRaises(ProjectError):
                    reconcile_tool.reconcile(api, apply=True, now=NOW)
                self.assertFalse(any(e[0] == "write" for e in api.events))

    def test_parent_candidate_excludes_already_registered_archived_parent(self):
        api = FakeAPI()
        archived = api.seed(1, archived=True)
        child = api.seed(2, state="OPEN")
        child.content.parent_content_id = archived.content.id
        child.content.has_parent = True
        missing = api.seed(3, state="OPEN")
        missing.content.parent_content_id = "another-parent"
        missing.content.has_parent = True
        result = reconcile_tool.reconcile(api, now=NOW)
        self.assertEqual(result.findings["unregistered_parent_candidate"], 1)

    def test_duplicate_active_and_archived_items_prevent_apply(self):
        api = FakeAPI()
        first = api.seed(1)
        api.records.append(Registered("another-project-item", first.content, True))
        with self.assertRaisesRegex(ValueError, "ambiguous item identity"):
            reconcile_tool.reconcile(api, apply=True, now=NOW)
        self.assertFalse(any(e[0] == "write" for e in api.events))

    def test_manual_edit_after_scan_prevents_old_update_even_same_values(self):
        api = FakeAPI()
        item = api.seed(1)
        def concurrent_update(current, request):
            # Same field values, but a newer item update after scanning.
            current.values[item.id] = replace(current.values[item.id], revision=NEW)
            return execute(current, request)
        result = reconcile_tool.reconcile(api, apply=True, update=concurrent_update, now=NOW)
        self.assertTrue(result.failed)
        self.assertFalse(any(e[0] == "write" for e in api.events))

    def test_changed_content_after_scan_prevents_completion(self):
        api = FakeAPI()
        item = api.seed(1)
        def concurrent_update(current, request):
            item.content.state = "OPEN"
            item.content.complete = False
            item.content.open = True
            return execute(current, request)
        result = reconcile_tool.reconcile(api, apply=True, update=concurrent_update, now=NOW)
        self.assertTrue(result.failed)
        self.assertFalse(any(e[0] == "write" for e in api.events))

    def test_partial_failure_stops_and_fresh_scan_recovers_without_duplicate_writes(self):
        api = FakeAPI()
        first = api.seed(1)
        second = api.seed(2)
        api.fail_write = "status"
        result = reconcile_tool.reconcile(api, apply=True, now=NOW)
        self.assertEqual((result.requested, result.confirmed, result.failed), (1, 0, True))
        self.assertIsNone(api.values[first.id].values["next_step"])
        self.assertEqual(api.values[second.id].values["next_step"], "template-working")
        self.assertFalse(any(e[:2] == ("write", second.id) for e in api.events))
        api.fail_write = None
        api.events.clear()
        result = reconcile_tool.reconcile(api, apply=True, now=NOW)
        self.assertEqual((result.confirmed, result.failed), (2, False))
        self.assertEqual([e[2] for e in api.events if e[:2] == ("write", first.id)], ["status"])

    def test_cli_generic_errors_and_aggregates_never_print_private_text(self):
        api = FakeAPI()
        api.seed(1, step="private hand-written note")
        output = []
        with patch.object(reconcile_tool, "ProjectAPI", return_value=api):
            rc = reconcile_tool.main([], client_factory=lambda: object(), output=output.append)
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(output[-1])["mode"], "dry_run")
        self.assertNotIn("private", output[-1])
        output.clear()
        with patch.object(reconcile_tool, "ProjectAPI", side_effect=RuntimeError("private backend error")):
            self.assertNotEqual(reconcile_tool.main([], client_factory=lambda: object(),
                                                    output=output.append), 0)
        self.assertEqual(output, ["SCAN_FAILED"])
        output.clear()
        self.assertNotEqual(reconcile_tool.main(["--private-input"], output=output.append), 0)
        self.assertEqual(output, ["INPUT_INVALID"])

    def test_explicit_private_report_contains_only_public_references_and_codes(self):
        api = FakeAPI()
        api.seed(1, step="sensitive free text")
        api.seed(2)
        output = []
        with patch.dict(os.environ, {}, clear=True), patch.object(reconcile_tool, "ProjectAPI", return_value=api):
            rc = reconcile_tool.main(["--private-report"], client_factory=lambda: object(), output=output.append)
        self.assertEqual(rc, 0)
        payload = json.loads(output[-1])
        self.assertTrue(payload["references"])
        self.assertTrue(all(set(row) == {"repository", "number", "kind", "finding", "repair_candidate"}
                            for row in payload["references"]))
        self.assertNotIn("private-content-", output[-1])
        self.assertNotIn("private-item-", output[-1])
        self.assertNotIn("sensitive free text", output[-1])
        self.assertFalse(any(entry[0] == "write" for entry in api.events))

    def test_private_report_is_refused_in_ci_before_token_access_or_apply(self):
        def forbidden():
            self.fail("token accessed for forbidden private report")
        for env in ({"CI": ""}, {"GITHUB_ACTIONS": "false"}):
            with self.subTest(env=env), patch.dict(os.environ, env, clear=True):
                output = []
                self.assertEqual(reconcile_tool.main(["--private-report"], client_factory=forbidden,
                                                      output=output.append), 2)
                self.assertEqual(output, ["PRIVATE_REPORT_LOCAL_ONLY"])
                with self.assertRaises(ValueError):
                    reconcile_tool.reconcile(None, private_report=True)
        output = []
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(reconcile_tool.main(["--private-report", "--apply"], client_factory=forbidden,
                                                  output=output.append), 2)
        self.assertEqual(output, ["INPUT_INVALID"])

    def test_missing_or_invalid_token_and_api_failure_are_nonzero(self):
        for code in (3, 4):
            output = []
            def fail():
                raise ProjectError("synthetic permission or scan failure", code)
            self.assertEqual(reconcile_tool.main([], client_factory=fail, output=output.append), code)
            self.assertEqual(output, ["SCAN_FAILED"])


if __name__ == "__main__":
    unittest.main()
