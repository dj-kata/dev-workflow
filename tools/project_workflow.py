"""Public Actions boundary: validate trusted context and suppress private output.

This wrapper is only for the trusted, opt-in Actions jobs. Do not print event
inputs, API responses, counts, argument vectors or exception details.
"""
from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib import request as urllib_request

try:
    from .project_diagnostics import PUBLIC_UPDATE_DIAGNOSTICS
except ImportError:  # Direct script entrypoint
    from project_diagnostics import PUBLIC_UPDATE_DIAGNOSTICS

REPO = "dj-kata/dev-workflow"
OWNER = "dj-kata"
REPO_ID = 1513457188
RECONCILE_CRON = "17 * * * *"
REPO_API = "https://api.github.com/repos/" + REPO
ALLOWED_REPOS = frozenset({REPO, "dj-kata/sdvx_helper"})
EVENTS = frozenset({
    "candidate", "working", "review", "verification", "decision", "setup",
    "resume", "handoff", "complete",
})
STEPS = EVENTS - {"complete"}
ACTIONS = frozenset({"review", "verification", "decision", "setup"})
STATUSES = frozenset({"todo", "in_progress", "done"})
CATEGORIES = frozenset({"theme", "task"})
UNSET = "unset"
UPDATE_KEYS = frozenset({
    "repository", "number", "kind", "event", "next_step_code",
    "expected_revision", "expected_status", "expected_action",
    "expected_next_step_code", "category", "expected_category",
    "resolved_action", "register", "apply", "retry_partial",
})
MAX_EVENT_BYTES = 1_048_576
ROOT = Path(__file__).resolve().parents[1]


class Rejected(ValueError):
    """A deliberately value-free error."""


def require(condition):
    if not condition:
        raise Rejected()


def choose(inputs, key, choices, default=None):
    require(key in inputs or default is not None)
    value = inputs.get(key, default)
    require(isinstance(value, str) and value in choices)
    return value


def boolean(inputs, key):
    value = inputs.get(key, False)
    require(type(value) is bool or (isinstance(value, str) and value in {"true", "false"}))
    return value is True or value == "true"


def revision(value):
    require(isinstance(value, str))
    require(re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", value))
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        raise Rejected() from None
    return value


def _context(mode, env, event):
    require(env.get("GITHUB_REPOSITORY") == REPO)
    require(env.get("GITHUB_REF") == "refs/heads/main")
    require(env.get("GITHUB_ACTOR") == OWNER)
    require(env.get("GITHUB_TRIGGERING_ACTOR") == OWNER)
    require(env.get("GITHUB_RUN_ATTEMPT") == "1")
    require(env.get("PROJECT_AUTOMATION_ENABLED") == "true")
    require(type(event) is dict)
    event_repo = event.get("repository")
    event_name = env.get("GITHUB_EVENT_NAME")
    require(event_name in ({"workflow_dispatch"} if mode == "update" else {"workflow_dispatch", "schedule"}))
    if event_name == "schedule":
        # GitHub documents schedule's cron expression, not a repository
        # webhook object. Pin the runner identity and verify REST in run().
        require(env.get("GITHUB_REPOSITORY_ID") == str(REPO_ID)
                and event.get("schedule") == RECONCILE_CRON)
        if "repository" in event:
            require(type(event_repo) is dict and event_repo.get("full_name") == REPO
                    and event_repo.get("id") == REPO_ID and event_repo.get("private") is False)
    else:
        require(isinstance(event_repo, dict) and event_repo.get("full_name") == REPO)
        sender = event.get("sender")
        require(isinstance(sender, dict) and sender.get("login") == OWNER)
    return event_name


def build_command(mode, env, event):
    """Construct only fixed script paths and validated codes, never shell text."""
    require(mode in {"update", "reconcile"})
    event_name = _context(mode, env, event)
    inputs = event.get("inputs", {})
    require(type(inputs) is dict)
    if mode == "update":
        require(not set(inputs) - UPDATE_KEYS)
        cmd = [sys.executable, str(ROOT / "tools" / "project_update.py"),
               "--workflow-diagnostic-exit"]
        repo = choose(inputs, "repository", ALLOWED_REPOS)
        number = inputs.get("number")
        require(type(number) is int or isinstance(number, str))
        require(re.fullmatch(r"[1-9][0-9]{0,9}", str(number)) and int(number) <= 2_147_483_647)
        cmd += ["--repository", repo, "--number", str(number),
                "--kind", choose(inputs, "kind", {"issue", "pr"}, "issue"),
                "--event", choose(inputs, "event", EVENTS),
                "--expected-revision", revision(inputs.get("expected_revision"))]
        for key, values in {
            "next_step_code": STEPS | {"clear"},
            "expected_status": STATUSES | {"clear"},
            "expected_action": ACTIONS | {"clear"},
            "expected_next_step_code": STEPS | {"clear"},
            "category": CATEGORIES,
            "expected_category": CATEGORIES | {"clear"},
            "resolved_action": ACTIONS,
        }.items():
            value = choose(inputs, key, values | {UNSET}, UNSET)
            if value != UNSET:
                # Clearing the next step is not a free-text value.
                if key == "next_step_code" and value == "clear":
                    cmd += ["--clear-next-step"]
                else:
                    cmd += ["--" + key.replace("_", "-"), value]
        registration = choose(inputs, "register", {"none", "theme", "owner_action"}, "none")
        if registration != "none":
            cmd += ["--register", registration]
        apply = boolean(inputs, "apply")
        retry = boolean(inputs, "retry_partial")
        if retry:
            cmd += ["--retry-partial"]
    else:
        require(not set(inputs) - {"apply"})
        cmd = [sys.executable, str(ROOT / "tools" / "project_reconcile.py")]
        if event_name == "schedule":
            require(not inputs and env.get("PROJECT_RECONCILE_SCHEDULE_ENABLED") == "true")
            apply = env.get("PROJECT_RECONCILE_AUTO_APPLY") == "true"
        else:
            apply = boolean(inputs, "apply")
    if apply:
        require(env.get("PROJECT_AUTOMATION_APPLY_ENABLED") == "true")
        cmd += ["--apply"]
    require(bool(env.get("PROJECT_TOKEN", "").strip()))
    return cmd


class _NoRedirect(urllib_request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise Rejected()


def verify_schedule_repository(env, *, opener=None):
    token = env.get("GITHUB_TOKEN", "")
    require(type(token) is str and token and not any(c.isspace() for c in token))
    req = urllib_request.Request(REPO_API, method="GET", headers={
        "Authorization": "Bearer " + token, "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28"})
    opener = opener or urllib_request.build_opener(_NoRedirect()).open
    with opener(req, timeout=20) as response:
        require(response.status == 200 and response.geturl() == REPO_API)
        body = response.read(MAX_EVENT_BYTES + 1)
    require(len(body) <= MAX_EVENT_BYTES)
    repo = json.loads(body)
    require(type(repo) is dict and repo.get("id") == REPO_ID
            and repo.get("full_name") == REPO and repo.get("private") is False
            and repo.get("default_branch") == "main")


def run(mode, env=None, *, runner=subprocess.run, repository_verifier=verify_schedule_repository):
    env = os.environ if env is None else env
    try:
        # Read the runner-provided JSON directly; no user values are interpolated
        # into the shell or written to an output file.
        path = Path(env["GITHUB_EVENT_PATH"])
        with path.open("rb") as stream:
            event_bytes = stream.read(MAX_EVENT_BYTES + 1)
        require(len(event_bytes) <= MAX_EVENT_BYTES)
        event = json.loads(event_bytes)
        cmd = build_command(mode, env, event)
        child_env = dict(env)
        if env.get("GITHUB_EVENT_NAME") == "schedule":
            repository_verifier(env)
            child_env.pop("GITHUB_TOKEN", None)
        result = runner(
            cmd, cwd=ROOT, env=child_env, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=600, check=False, shell=False,
        )
        if mode == "update" and type(result.returncode) is int:
            category = PUBLIC_UPDATE_DIAGNOSTICS.get(result.returncode)
            if category is not None:
                # Both streams remain discarded. The only extra output is
                # one literal from the allowlist, not an API or CLI string.
                print("Project automation failed: " + category +
                      ". Recheck before retrying; no automatic retry.")
                return 1
        require(result.returncode == 0)
    except Exception:
        # Never stringify an exception, HTTP body, arguments, field or event.
        print("Project automation failed or was not authorized.")
        return 1
    print("Project automation command completed successfully.")
    return 0


if __name__ == "__main__":
    sys.exit(run(sys.argv[1] if len(sys.argv) == 2 else ""))
