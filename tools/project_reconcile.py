"""Read-only Project consistency scan; narrow repairs require explicit opt-in.

All item identities and field values stay in process memory. The CLI reports
fixed category names and counts by default. On a trusted local terminal only,
an explicit dry-run report may identify eligible public issues/PRs by reference.
"""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import os
from typing import Iterable

try:
    from .project_api import GraphQLClient, ProjectAPI, ProjectError
    from .project_update import Request, execute
except ImportError:  # Direct script entry point.
    from project_api import GraphQLClient, ProjectAPI, ProjectError
    from project_update import Request, execute


@dataclass(frozen=True, repr=False)
class Snapshot:
    """Normalized immutable input from one successfully read Project item."""
    content_id: str
    repository: str
    number: int
    kind: str
    state: str
    state_reason: str | None
    status: str | None
    action: str | None
    next_step: str | None
    revision: str
    content_updated_at: str | None
    merged: bool = False
    reopened_at: str | None = None
    child_total: int | None = None
    child_completed: int | None = None
    parent_content_id: str | None = None
    category: str | None = None
    target: str | None = None


@dataclass(frozen=True, repr=False)
class Repair:
    snapshot: Snapshot
    event: str


@dataclass(frozen=True, repr=False)
class Plan:
    findings: tuple[tuple[str, Snapshot], ...]
    repairs: tuple[Repair, ...]


def instant(value: str | None) -> datetime | None:
    """Unknown/malformed/missing/naive timestamps are not evidence."""
    if not value or not isinstance(value, str):
        return None
    try:
        timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if timestamp.tzinfo is None:
        return None
    return timestamp.astimezone(timezone.utc)


def _terminal(item: Snapshot) -> bool:
    return (item.kind == "pr" and item.state == "MERGED" and item.merged or
            item.kind == "issue" and item.state == "CLOSED"
            and item.state_reason == "COMPLETED")


def _open(item: Snapshot) -> bool:
    return item.kind in ("issue", "pr") and item.state == "OPEN" and not item.merged


def plan(items: Iterable[Snapshot], *, now: datetime | None = None,
         stale_days: int = 14, registered_ids: Iterable[str] = ()) -> Plan:
    """Classify an entire, successfully read snapshot before proposing updates."""
    now = now or datetime.now(timezone.utc)
    items = tuple(items)
    ids = set()
    for item in items:
        if not item.content_id or item.content_id in ids:
            raise ValueError("ambiguous item identity")
        ids.add(item.content_id)
    ids.update(registered_ids)
    findings: list[tuple[str, Snapshot]] = []
    repairs: list[Repair] = []
    for item in items:
        def finding(code: str):
            findings.append((code, item))

        if item.action and not item.next_step:
            finding("owner_action_without_next_step")
        if item.parent_content_id and item.parent_content_id not in ids:
            # Candidate only: the parent may intentionally be omitted.
            finding("unregistered_parent_candidate")
        if item.target not in ("now", "candidate", None):
            finding("unknown_target")
            continue
        if item.category not in ("theme", "task", None):
            finding("unknown_category")
            continue
        if item.status not in ("todo", "in_progress", "done", None):
            finding("unknown_status")
            continue
        if item.action not in ("review", "verification", "decision", "setup", None):
            finding("unknown_action")
            continue
        # A hand-entered next step, or owner-oriented template even with the
        # owner-action field blank, may express outstanding independent work.
        clearable_next_step = item.next_step in ("candidate", "working", "resume", "handoff", None)
        if item.next_step and not clearable_next_step and item.action is None:
            finding("next_step_requires_confirmation")

        if _terminal(item):
            if item.status != "done":
                finding("terminal_status")
            if item.action:
                # Completion of content does not prove which independent
                # owner action is resolved. Never clear an ambiguous action.
                finding("terminal_owner_action")
            if item.next_step:
                finding("terminal_next_step")
            if (item.status != "done" or item.next_step) and not item.action and clearable_next_step:
                # A valid revision is required for compare-before-write.
                if instant(item.revision) is not None and instant(item.content_updated_at) is not None:
                    repairs.append(Repair(item, "complete"))
                else:
                    finding("missing_revision")
            continue

        if item.kind == "pr" and item.state == "CLOSED":
            finding("closed_unmerged")
            continue
        if item.kind == "issue" and item.state == "CLOSED":
            finding("not_planned" if item.state_reason == "NOT_PLANNED" else "unknown_closed_reason")
            continue
        if not _open(item):
            finding("unknown_content_state")
            continue

        if item.status == "done":
            finding("open_done")
            reopened, revision = instant(item.reopened_at), instant(item.revision)
            # A human edit after re-open wins. OPEN by itself is not evidence
            # of a re-open (or of the user's preferred nonterminal state).
            if (reopened is not None and revision is not None and reopened > revision
                    and instant(item.content_updated_at) is not None
                    and not item.action and not item.next_step):
                repairs.append(Repair(item, "reopen"))
            else:
                finding("reopen_not_proven")
        if (item.kind == "issue" and type(item.child_total) is int
                and item.child_total > 0 and item.child_completed == item.child_total):
            finding("parent_children_complete")
        activity = [instant(item.revision), instant(item.content_updated_at)]
        if (item.status in ("todo", "in_progress") and all(activity)
                and max(activity) <= now - timedelta(days=stale_days)):
            finding("stale_activity")

    return Plan(tuple(findings), tuple(repairs))


_UNKNOWN = "unknown"


def _code(options: dict, actual):
    if actual is None:
        return None
    return next((code for code, value in options.items() if actual == value), _UNKNOWN)


def scan(api, *, now: datetime | None = None) -> Plan:
    """Exhaust every page and read every eligible item before any repair."""
    schema = api.resolve()
    records = tuple(api.items(schema))
    seen = set()
    snapshots = []
    for registered in records:
        content = registered.content
        # P3 returns None for draft/unsupported/private/disallowed content;
        # never disclose it or attempt to infer its identity.
        if content is None:
            continue
        if content.id in seen:
            raise ValueError("ambiguous item identity")
        seen.add(content.id)
        if registered.archived:
            continue
        if content.repository not in api.config.repositories:
            raise ValueError("ineligible repository")
        item = api.read_item(schema, registered)
        if item.content_id != content.id or item.id != registered.id:
            raise ValueError("item identity changed")
        values = item.values
        snapshots.append(Snapshot(
            content.id, content.repository, content.number, content.kind,
            content.state, content.reason,
            _code(schema.fields["status"].options, values["status"]),
            _code(schema.fields["action"].options, values["action"]),
            _code(api.config.next_steps, values["next_step"]),
            item.revision, content.revision,
            merged=content.merged, reopened_at=content.reopened_at,
            child_total=content.subissues, child_completed=content.completed_subissues,
            parent_content_id=content.parent_content_id,
            category=_code(schema.fields["category"].options, values["category"]),
            target=_code(schema.fields["target"].options, values["target"]),
        ))
    return plan(snapshots, now=now, registered_ids=seen)


@dataclass(frozen=True)
class Report:
    """Fixed aggregate categories, with opt-in local public-content references."""
    findings: dict
    candidates: int
    requested: int
    confirmed: int
    mutations: int
    failed: bool
    references: tuple = field(default=(), repr=False)


def _private_report_allowed():
    # Refuse even empty/false CI variables: they can indicate CI execution.
    return "GITHUB_ACTIONS" not in os.environ and "CI" not in os.environ


def reconcile(api, *, apply: bool = False, update=execute, now: datetime | None = None,
              private_report: bool = False) -> Report:
    """Fail closed on scan errors; stop immediately after a failed repair."""
    if type(apply) is not bool or type(private_report) is not bool:
        raise ValueError("invalid flags")
    if private_report and (apply or not _private_report_allowed()):
        raise ValueError("private report requires a trusted local dry-run")
    result = scan(api, now=now)
    requested = confirmed = mutations = 0
    failed = False
    if apply:
        for repair in result.repairs:
            item = repair.snapshot
            requested += 1
            try:
                # A request is always conditional and existing-item-only.
                # No registration, category update, target change, or automatic
                # acknowledgement of an independent owner action is authorized.
                request = Request(
                    repository=item.repository, number=item.number, kind=item.kind,
                    event=repair.event, expected_revision=item.content_updated_at,
                    expected_item_revision=item.revision,
                    expected_status=item.status or "clear",
                    expected_action="clear",
                    expected_next_step_code=item.next_step or "clear",
                    expected_category=item.category or "clear",
                    register="none", apply=True,
                )
                outcome = update(api, request)
                if outcome.status not in ("UPDATED", "UNCHANGED"):
                    raise ValueError("unconfirmed update")
                confirmed += 1
                mutations += outcome.mutation_count
            except Exception:
                # This may be a partial/uncertain mutation: the next scan
                # must derive its plan from current observed state. Never
                # retry blindly, continue to another item, or print details.
                failed = True
                break
    references = ()
    if private_report:
        # Only references to API-validated, allowlisted public content.
        # No item/node IDs, titles, free text, raw field values or timestamps.
        repair_keys = {r.snapshot.content_id for r in result.repairs}
        references = tuple({
            "repository": item.repository, "number": item.number,
            "kind": item.kind, "finding": code,
            "repair_candidate": item.content_id in repair_keys,
        } for code, item in result.findings)
    return Report(dict(Counter(code for code, _ in result.findings)),
                  len(result.repairs), requested, confirmed, mutations, failed, references)


class SafeParser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError("invalid flags")


def main(argv=None, *, client_factory=GraphQLClient.from_env, output=print):
    try:
        parser = SafeParser(description=__doc__)
        modes = parser.add_mutually_exclusive_group()
        modes.add_argument("--apply", action="store_true",
                           help="allow narrowly verified existing-item repairs")
        modes.add_argument("--private-report", action="store_true",
                           help="local dry-run only: include public issue/PR references; never publish this output")
        try:
            options = parser.parse_args(argv)
        except ValueError:
            output("INPUT_INVALID")
            return 2
        if options.private_report and not _private_report_allowed():
            output("PRIVATE_REPORT_LOCAL_ONLY")
            return 2
        result = reconcile(ProjectAPI(client_factory()), apply=options.apply,
                           private_report=options.private_report)
        payload = {
            "mode": "apply" if options.apply else "dry_run",
            "findings": result.findings,
            "candidates": result.candidates,
            "requested": result.requested,
            "confirmed": result.confirmed,
            "confirmed_mutations": result.mutations,
            "status": "repair_failed_recheck_required" if result.failed else "ok",
        }
        if options.private_report:
            payload["references"] = result.references
        output(json.dumps(payload, sort_keys=True))
        return 5 if result.failed else 0
    except ProjectError as exc:
        output("SCAN_FAILED")
        return exc.exit_code if exc.exit_code in (1, 2, 3, 4, 5) else 1
    except Exception:
        output("SCAN_FAILED")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
