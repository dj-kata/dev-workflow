"""Safe Project lifecycle CLI (dry-run default). All public output is fixed codes."""

import argparse
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable

try:
    from .project_api import GraphQLClient, ProjectAPI, ProjectError, load_config
    from .project_diagnostics import UpdateDiagnostic
except ImportError:  # Direct script entrypoint
    from project_api import GraphQLClient, ProjectAPI, ProjectError, load_config
    from project_diagnostics import UpdateDiagnostic

EVENTS = ("candidate", "working", "review", "verification", "decision", "setup",
          "resume", "handoff", "complete", "reopen")
OWNER_ACTIONS = ("review", "verification", "decision", "setup")
STATUSES = ("todo", "in_progress", "done")
CATEGORIES = ("theme", "task")
REGISTRATION = ("none", "theme", "owner_action")
# None means no request; the code "clear" explicitly requests/attests a blank.


@dataclass(frozen=True, repr=False)
class Request:
    repository: str
    number: int
    kind: str
    event: str
    expected_revision: str | None = None
    expected_item_revision: str | None = None
    expected_status: str | None = None
    expected_action: str | None = None
    expected_next_step_code: str | None = None
    expected_category: str | None = None
    category: str | None = None
    next_step_code: str | None = None
    resolved_action: str | None = None
    register: str = "none"
    apply: bool = False
    retry_partial: bool = False
    # Trusted in-process guard; never parsed from CLI or ingress JSON.
    _before_mutation: Callable[[], None] | None = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class Result:
    status: str
    mutation_count: int = 0


def _timestamp(value):
    if (not isinstance(value, str)
            or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z", value)):
        raise ProjectError("REVISION_INVALID", 2)
    try:
        return datetime.fromisoformat(value[:-1] + "+00:00").astimezone(timezone.utc)
    except ValueError:
        raise ProjectError("REVISION_INVALID", 2) from None


def _validate(config, request):
    if (request.repository not in config.repositories
            or type(request.number) is not int or not 0 < request.number <= 2**31 - 1
            or request.kind not in ("issue", "pr") or request.event not in EVENTS
            or request.register not in REGISTRATION or type(request.apply) is not bool
            or type(request.retry_partial) is not bool):
        raise ProjectError("INPUT_INVALID_OR_TARGET_NOT_ALLOWED", 2)
    allowed = (
        (request.expected_status, STATUSES + ("clear",)),
        (request.expected_action, OWNER_ACTIONS + ("clear",)),
        (request.expected_next_step_code, tuple(config.next_steps) + ("clear",)),
        (request.expected_category, CATEGORIES + ("clear",)),
        (request.category, CATEGORIES),
        (request.next_step_code, tuple(config.next_steps) + ("clear",)),
        (request.resolved_action, OWNER_ACTIONS),
    )
    if any(value is not None and value not in codes for value, codes in allowed):
        raise ProjectError("INPUT_INVALID", 2)
    if request.expected_revision is None:
        raise ProjectError("EXPECTED_REVISION_REQUIRED", 2)
    _timestamp(request.expected_revision)
    if request.expected_item_revision is not None:
        _timestamp(request.expected_item_revision)
    if (request.event in OWNER_ACTIONS
            and request.next_step_code not in (None, request.event)):
        raise ProjectError("OWNER_ACTION_NEXT_STEP_MISMATCH", 2)
    if request.event == "complete" and request.next_step_code not in (None, "clear"):
        raise ProjectError("COMPLETE_NEXT_STEP_MUST_CLEAR", 2)
    if request.event == "reopen" and (request.register != "none"
                                     or request.next_step_code is not None
                                     or request.resolved_action is not None):
        raise ProjectError("REOPEN_INPUT_INVALID", 2)


def _check_content(content, request, before=None):
    if request.expected_revision is not None and _timestamp(content.revision) != _timestamp(request.expected_revision):
        raise ProjectError("STALE_CONTENT_REVISION", 4)
    if before is not None and content != before:
        raise ProjectError("CONTENT_CHANGED", 4)
    if request.event == "complete":
        if not content.complete:
            raise ProjectError("CONTENT_NOT_COMPLETED", 4)
    elif not content.open:
        raise ProjectError("CONTENT_TERMINAL_OR_NOT_OPEN", 4)


def _eligibility(content, request):
    if request.register == "theme":
        # Require explicit selection and actual root/parent theme, never infer
        # from title, labels, or caller-supplied kind alone.
        if content.kind != "issue" or content.has_parent or not content.open:
            raise ProjectError("REGISTRATION_THEME_NOT_ELIGIBLE", 2)
        return "theme"
    if request.register == "owner_action":
        if (request.event not in OWNER_ACTIONS or not content.open
                or content.kind == "issue" and not content.has_parent):
            raise ProjectError("REGISTRATION_OWNER_ACTION_NOT_ELIGIBLE", 2)
        return "task"
    return None


def _value(config, schema, key, code):
    if code == "clear":
        return None
    if key == "next_step":
        return config.next_steps[code]
    return schema.fields[key].options[code]


def _desired(config, schema, request, category):
    event = request.event
    status = "todo" if event == "candidate" else "done" if event == "complete" else "in_progress"
    desired = {"status": _value(config, schema, "status", status)}
    if category is not None:
        desired["category"] = _value(config, schema, "category", category)
    if event in OWNER_ACTIONS:
        desired["action"] = _value(config, schema, "action", event)
    elif request.resolved_action is not None or event == "complete":
        desired["action"] = None
    # Preserve by default; only explicit clear or terminal completion clears.
    if event == "complete":
        desired["next_step"] = None
    elif request.next_step_code is not None:
        desired["next_step"] = _value(config, schema, "next_step", request.next_step_code)
    return desired


def _expected(config, schema, request):
    codes = {"status": request.expected_status, "category": request.expected_category,
             "action": request.expected_action, "next_step": request.expected_next_step_code}
    return {key: _value(config, schema, key, code) for key, code in codes.items()
            if code is not None}


def _validate_reopen(schema, content, item, request):
    status = schema.fields["status"].options
    if request.event == "reopen":
        if (content.reopened_at is None or not content.open
                or item.values["status"] not in (status["done"], status["in_progress"])
                or item.values["status"] == status["done"]
                   and _timestamp(content.reopened_at) <= _timestamp(item.revision)
                or item.values["action"] is not None or item.values["next_step"] is not None):
            raise ProjectError("REOPEN_NOT_PROVEN", 4)
    elif item.values["status"] == status["done"] and request.event != "complete":
        raise ProjectError("DONE_ITEM_GUARD", 4)
    if request.event == "candidate" and item.values["status"] == status["in_progress"]:
        raise ProjectError("ACTIVE_ITEM_NOT_CANDIDATE", 4)


def _registration_defaults(schema):
    # GitHub's standard workflow may populate Todo as soon as a fresh item
    # is registered. All other tracked writable fields must start blank.
    return {"status": (None, schema.fields["status"].options["todo"]),
            "category": (None,), "action": (None,), "next_step": (None,)}


def _validate_new_registration(schema, request, desired, expected):
    """An absent row is not a stale existing row or an uncertain retry."""
    if request.expected_item_revision is not None:
        raise ProjectError("STALE_PROJECT_ITEM_REVISION", 4)
    if request.retry_partial:
        # Recovery can update an item confirmed to exist, never recreate an
        # absent item (e.g. after a manual removal).
        raise ProjectError("PARTIAL_RETRY_ITEM_MISSING", 4)
    if request.resolved_action is not None:
        # Absence supplies no existing action that could have been resolved.
        raise ProjectError("NEW_REGISTRATION_RESOLUTION_INVALID", 4)
    defaults = _registration_defaults(schema)
    if any(value not in defaults[key] for key, value in expected.items()):
        raise ProjectError("NEW_REGISTRATION_EXPECTATION_INVALID", 4)
    if desired.get("action") is not None and desired.get("next_step") is None:
        raise ProjectError("OWNER_ACTION_REQUIRES_NEXT_STEP", 4)


def _check_expected(config, schema, request, content, item, desired, expected,
                    *, newly_registered=False):
    actual = item.values
    changed = {key: value for key, value in desired.items() if actual[key] != value}
    action = actual["action"]
    if newly_registered:
        # Validate before the no-op shortcut as well. An intervening
        # custom workflow or manual edit is not the fresh default state,
        # even if it has set all desired fields to the proposed values.
        defaults = _registration_defaults(schema)
        if any(actual[key] not in values for key, values in defaults.items()):
            raise ProjectError("NEW_ITEM_CHANGED", 4)
    _validate_reopen(schema, content, item, request)
    # Never replace or clear a different outstanding action without specific
    # resolution. An unchanged action is not evidence that its work is done.
    if action is not None:
        if request.event == "candidate" and request.resolved_action is None:
            raise ProjectError("OWNER_ACTION_PENDING", 4)
        replacing = "action" in changed
        if replacing:
            if request.resolved_action is None or action != _value(config, schema, "action", request.resolved_action):
                raise ProjectError("OWNER_ACTION_NOT_RESOLVED", 4)
        elif "next_step" in changed and request.event not in OWNER_ACTIONS:
            raise ProjectError("OWNER_ACTION_PENDING", 4)
    if request.resolved_action is not None:
        resolved = _value(config, schema, "action", request.resolved_action)
        if action not in (resolved, desired.get("action", object())):
            raise ProjectError("RESOLVED_ACTION_MISMATCH", 4)
    # A pending owner action must retain usable guidance. Unknown existing
    # next-step text stays untouched unless owner supplies a known matching
    # expectation; clear while action stays active is forbidden.
    final_action = desired.get("action", action)
    final_next = desired.get("next_step", actual["next_step"])
    if final_action is not None and (final_next is None or
                                     "action" in changed and request.next_step_code is None):
        raise ProjectError("OWNER_ACTION_REQUIRES_NEXT_STEP", 4)
    # An unchanged manually edited next step may be preserved. But known,
    # contradictory template guidance must not be accepted as a valid plan.
    if final_action is not None and final_next in config.next_steps.values():
        matching = next((code for code, option in schema.fields["action"].options.items()
                         if option == final_action), None)
        if matching is None or final_next != config.next_steps[matching]:
            raise ProjectError("OWNER_ACTION_NEXT_STEP_MISMATCH", 4)
    # A fully desired state is read-only/idempotent. For partially applied
    # mutations, only explicit retry mode accepts a mixture of original and
    # intended values; mismatches and unknown manual values fail closed.
    if not changed:
        return changed
    if not newly_registered:
        # Dry-run is an executable plan, not an incomplete diagnostic.
        if any(key not in expected for key in desired):
            raise ProjectError("EXPECTED_FIELDS_REQUIRED", 2)
        # Validate provided expectations even for preserved fields.
        for key, value in expected.items():
            if actual[key] == value:
                continue
            if request.retry_partial and key in desired and actual[key] == desired[key]:
                continue
            raise ProjectError("STALE_PROJECT_FIELDS", 4)
    return changed


def _public_update_diagnostic(exc):
    """Return only a coarse fixed category (never a private code or detail)."""
    # The normal execute() contract deliberately collapses every failure
    # after an attempted mutation to exit 5. Do not recover or publish the
    # underlying reason, even if it resembles a public revision mismatch.
    if isinstance(exc, ProjectError) and exc.exit_code == 5:
        return UpdateDiagnostic.STATE_OR_UNCERTAIN_RECHECK
    if not isinstance(exc, ProjectError):
        return UpdateDiagnostic.UNKNOWN_RECHECK
    if exc.code == "STALE_CONTENT_REVISION":
        # The requested reference and its revision are public inputs.
        return UpdateDiagnostic.PUBLIC_REVISION_RECHECK
    if exc.exit_code == 2:
        return UpdateDiagnostic.INPUT_OR_CONFIGURATION_INVALID
    if exc.exit_code == 3 or exc.code in (
            "API_RATE_LIMIT", "API_TEMPORARY_FAILURE", "API_GRAPHQL_ERROR",
            "API_HTTP_ERROR", "API_RESPONSE_INVALID"):
        return UpdateDiagnostic.API_OR_ACCESS_RECHECK
    if exc.exit_code in (4, 5):
        return UpdateDiagnostic.STATE_OR_UNCERTAIN_RECHECK
    return UpdateDiagnostic.UNKNOWN_RECHECK


def execute(api, request):
    """Plan and optionally execute with optimistic read checks, not a CAS.

    No mutation is blindly retried. A failure after any attempted write is
    reported as partial/uncertain, and the caller must re-read or explicitly
    retry with the original expectations. API cannot guarantee atomicity.
    """
    config = api.config
    _validate(config, request)
    content = api.content(request.repository, request.number, request.kind)
    _check_content(content, request)
    registration_category = _eligibility(content, request)
    category = request.category or registration_category
    if (request.category is not None and registration_category is not None
            and request.category != registration_category):
        raise ProjectError("REGISTRATION_CATEGORY_MISMATCH", 2)
    if category == "theme" and (content.kind != "issue" or content.has_parent):
        raise ProjectError("CATEGORY_NOT_ELIGIBLE", 2)
    if category == "task" and content.kind == "issue" and not content.has_parent and content.subissues:
        raise ProjectError("CATEGORY_NOT_ELIGIBLE", 2)
    schema = api.resolve()
    desired = _desired(config, schema, request, category)
    expected = _expected(config, schema, request)
    registered = api.find(schema, content)
    # First registration requires positive explicit eligibility. Dry-run
    # reports plan but never calls add, write, or clear.
    if registered is None and registration_category is None:
        raise ProjectError("NOT_REGISTERED_EXPLICIT_SELECTION_REQUIRED", 4)
    mutations = 0
    # This conservative flag means entry into the adapter, not proof of
    # a transport send. B1's worker additionally requires its own monotonic
    # dispatch evidence before resolving a proven-unsent failure. The
    # generic/P4/P6/legacy P9 callers retain this conservative behavior.
    attempted = False

    def check_context():
        new_content = api.content(request.repository, request.number, request.kind)
        _check_content(new_content, request, before=content)
        if api.resolve() != schema:
            raise ProjectError("PROJECT_SCHEMA_CHANGED", 4)

    try:
        if registered is None:
            # Every request-derived registration precondition is evaluated
            # identically for a preview and a write, before attempting add.
            _validate_new_registration(schema, request, desired, expected)
            api.require_fresh_registration(schema, content)
            if not request.apply:
                return Result("DRY_RUN_REGISTRATION")
            check_context()
            if api.find(schema, content) is not None:
                raise ProjectError("REGISTRATION_CHANGED", 4)
            api.require_fresh_registration(schema, content)
            if request._before_mutation is not None:
                request._before_mutation()
            attempted = True
            new_id = api.add(schema, content)
            mutations += 1
            registered = api.find(schema, content)
            if registered is None or registered.id != new_id:
                raise ProjectError("REGISTRATION_READBACK_MISMATCH", 4)
            check_context()
            item = api.read_item(schema, registered)
            changed = _check_expected(config, schema, request, content, item, desired, expected,
                                      newly_registered=True)
        else:
            item = api.read_item(schema, registered)
            if (request.expected_item_revision is not None
                    and _timestamp(item.revision) != _timestamp(request.expected_item_revision)):
                raise ProjectError("STALE_PROJECT_ITEM_REVISION", 4)
            changed = _check_expected(config, schema, request, content, item, desired, expected)
        if not request.apply:
            return Result("DRY_RUN_CHANGE" if changed else "UNCHANGED")
        # Re-read even for a no-op; a successful no-op is a verified state,
        # not merely a previous snapshot. Check entire tracked snapshot.
        # Write status last (especially Done). Partial state is never
        # labelled completed before fields were verified.
        for key in ("category", "action", "next_step", "status"):
            if key not in changed:
                continue
            check_context()
            before = api.read_item(schema, registered)
            if before != item:
                raise ProjectError("PROJECT_ITEM_CONFLICT", 4)
            if request._before_mutation is not None:
                request._before_mutation()
            attempted = True
            api.write_field(schema, item, key, changed[key])
            mutations += 1
            after = api.read_item(schema, registered)
            expected_values = {**item.values, key: changed[key]}
            if after.values != expected_values or after.id != item.id or after.content_id != item.content_id:
                raise ProjectError("MUTATION_READBACK_MISMATCH", 4)
            item = after
        check_context()
        final = api.read_item(schema, registered)
        if final != item or any(final.values[key] != value for key, value in desired.items()):
            raise ProjectError("FINAL_READBACK_MISMATCH", 4)
        return Result("UPDATED" if mutations else "UNCHANGED", mutations)
    except (Exception, KeyboardInterrupt):
        if attempted:
            raise ProjectError("PARTIAL_OR_UNCERTAIN_UPDATE_RECHECK", 5) from None
        raise


class _SafeParser(argparse.ArgumentParser):
    def error(self, message):
        # argparse's default can echo untrusted/private values.
        raise ProjectError("INPUT_INVALID", 2)


def _parse(config, argv):
    parser = _SafeParser(description=__doc__)
    parser.add_argument("--repository", required=True, choices=config.repositories)
    parser.add_argument("--number", required=True, type=int)
    parser.add_argument("--kind", required=True, choices=("issue", "pr"))
    parser.add_argument("--event", required=True, choices=EVENTS)
    parser.add_argument("--expected-revision")
    parser.add_argument("--expected-status", choices=STATUSES + ("clear",))
    parser.add_argument("--expected-action", choices=OWNER_ACTIONS + ("clear",))
    parser.add_argument("--expected-next-step-code", choices=tuple(config.next_steps) + ("clear",))
    parser.add_argument("--expected-category", choices=CATEGORIES + ("clear",))
    parser.add_argument("--category", choices=CATEGORIES)
    next_step = parser.add_mutually_exclusive_group()
    next_step.add_argument("--next-step-code", choices=tuple(config.next_steps) + ("clear",))
    next_step.add_argument("--clear-next-step", dest="next_step_code", action="store_const", const="clear")
    parser.add_argument("--resolved-action", choices=OWNER_ACTIONS)
    parser.add_argument("--register", choices=REGISTRATION, default="none")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--retry-partial", action="store_true")
    return Request(**vars(parser.parse_args(argv)))


def main(argv=None, client_factory=GraphQLClient.from_env, output=print, *,
         workflow_diagnostics=False):
    try:
        config = load_config()
        request = _parse(config, argv)
        _validate(config, request)  # reject bad input before accessing token/API
        api = ProjectAPI(client_factory(), config)
        execute(api, request)
        # Even "already registered" or "changed" may expose Private Project
        # membership/values when paired with public Actions input.
        output("UPDATE_VERIFIED" if request.apply else "DRY_RUN_COMPLETED")
        return 0
    except ProjectError as exc:
        output({2: "INPUT_OR_CONFIGURATION_INVALID", 3: "API_PERMISSION_OR_TOKEN",
                4: "UPDATE_BLOCKED", 5: "PARTIAL_OR_UNCERTAIN_UPDATE_RECHECK"}
               .get(exc.exit_code, "API_FAILURE"))
        return int(_public_update_diagnostic(exc)) if workflow_diagnostics else exc.exit_code
    except Exception:
        # Never include exception repr, server messages, tracebacks or inputs.
        output("UNEXPECTED_FAILURE")
        return int(UpdateDiagnostic.UNKNOWN_RECHECK) if workflow_diagnostics else 1


if __name__ == "__main__":
    args = sys.argv[1:]
    # Fixed protocol flag inserted by the trusted wrapper, not exposed as a
    # dispatch input. The ordinary local CLI keeps its historic exit codes.
    workflow_diagnostics = args[:1] == ["--workflow-diagnostic-exit"]
    raise SystemExit(main(args[1:] if workflow_diagnostics else args,
                          workflow_diagnostics=workflow_diagnostics))
