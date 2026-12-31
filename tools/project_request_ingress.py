"""P9 pilot ingress. REST reads only; comments and credentials are never logged.

An App-authored request is not owner approval. The separate approval route
must be independently protected by the owner; REST null App metadata alone
does not prove human intent. No standing policy is enabled here.
"""
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
import re
from urllib import request as urllib_request

try:
    from .project_update import Request, OWNER_ACTIONS, STATUSES, CATEGORIES, _timestamp, _validate
    from .project_api import load_config, ProjectError, HISTORY_REPOSITORIES, EXECUTION_REPOSITORIES
except ImportError:
    from project_update import Request, OWNER_ACTIONS, STATUSES, CATEGORIES, _timestamp, _validate
    from project_api import load_config, ProjectError, HISTORY_REPOSITORIES, EXECUTION_REPOSITORIES


API = "https://api.github.com"
REPOSITORY = "dj-kata/dev-workflow"
OWNER_ID = 61326119
OWNER_LOGIN = "dj-kata"
APP_ID = 1144995
APP_SLUG = "chatgpt-codex-connector"
REQUEST_PREFIX = "project-request/v1\n"
APPROVAL_PREFIX = "project-approve/v1\n"
RECOVERY_PREFIX = "project-recover/v1\n"
REQUEST_EVENTS = ("working", "review", "verification", "decision", "resume", "complete")
AGENT_LABELS = ("dot", "codex", "chatgpt", "unknown")
MAX_COMMENT_BYTES = 4096
MAX_RESPONSE_BYTES = 10 * 1024 * 1024
MAX_PAGES = 100
REQUEST_REQUIRED = frozenset(("repository", "number", "kind", "event",
    "expected_revision", "expected_status", "expected_action",
    "expected_next_step_code", "expected_category", "apply"))
REQUEST_OPTIONAL = frozenset(("next_step_code", "resolved_action", "register", "reported_agent", "authorization"))


class IngressError(Exception):
    """Only fixed public-safe error codes escape the boundary."""


def _require(condition, code="INGRESS_INVALID"):
    if not condition:
        raise IngressError(code)


def _positive_id(value):
    return type(value) is int and 0 < value <= 2**63 - 1


def _json_object(pairs):
    result = {}
    for key, value in pairs:
        _require(key not in result, "INGRESS_DUPLICATE_KEY")
        result[key] = value
    return result


def _load_json(body):
    def bad_constant(_):
        raise IngressError("INGRESS_INVALID_JSON")
    try:
        return json.loads(body, object_pairs_hook=_json_object,
                          parse_constant=bad_constant)
    except (ValueError, RecursionError, TypeError):
        raise IngressError("INGRESS_INVALID_JSON") from None


def _body(comment, prefix):
    body = comment.get("body")
    _require(isinstance(body, str) and body.startswith(prefix))
    try:
        raw = body.encode("utf-8", errors="strict")
    except UnicodeError:
        raise IngressError("INGRESS_INVALID_UTF8") from None
    _require(len(raw) <= MAX_COMMENT_BYTES, "INGRESS_BODY_TOO_LARGE")
    content = _load_json(body[len(prefix):])
    _require(type(content) is dict)
    return content, hashlib.sha256(raw).hexdigest()


def _time(value):
    try:
        return _timestamp(value)
    except ProjectError:
        raise IngressError("INGRESS_INVALID_TIME") from None


@dataclass(frozen=True)
class IngressConfig:
    repository_id: int
    issue_number: int
    issue_id: int
    ttl_seconds: int = 24 * 60 * 60

    def __post_init__(self):
        _require(all(_positive_id(v) for v in
                     (self.repository_id, self.issue_number, self.issue_id)))
        _require(type(self.ttl_seconds) is int and 60 <= self.ttl_seconds <= 86400)


@dataclass(frozen=True, repr=False)
class RequestEnvelope:
    comment_id: int
    digest: str
    created_at: datetime
    request: Request
    reported_agent: str | None = None
    authorization: str = "individual"


@dataclass(frozen=True, repr=False)
class Approval:
    comment_id: int
    request_id: int
    digest: str
    created_at: datetime


@dataclass(frozen=True, repr=False)
class Recovery:
    comment_id: int
    request_id: int
    digest: str
    created_at: datetime


def _comment_metadata(comment, config, now, *, approval=False):
    _require(type(comment) is dict)
    ident = comment.get("id")
    _require(_positive_id(ident))
    root = f"{API}/repos/{REPOSITORY}/issues"
    _require(comment.get("issue_url") == f"{root}/{config.issue_number}"
             and comment.get("url") == f"{root}/comments/{ident}")
    user = comment.get("user")
    _require(type(user) is dict and user.get("id") == OWNER_ID
             and type(user.get("id")) is int and user.get("login") == OWNER_LOGIN
             and user.get("type") == "User" and comment.get("author_association") == "OWNER",
             "INGRESS_WRONG_AUTHOR")
    _require("performed_via_github_app" in comment, "INGRESS_APP_METADATA_MISSING")
    app = comment["performed_via_github_app"]
    if approval:
        _require(app is None, "INGRESS_APPROVAL_NOT_DIRECT")
    else:
        _require(type(app) is dict and type(app.get("id")) is int
                 and app["id"] == APP_ID and app.get("slug") == APP_SLUG,
                 "INGRESS_UNKNOWN_APP")
    created = _time(comment.get("created_at"))
    updated = _time(comment.get("updated_at"))
    # GitHub timestamps can have second-level resolution; equality does
    # not prove no edit before first read. Digest-bound approval and direct
    # revalidation detect observable changes, not all possible edit history.
    _require(created == updated and comment["created_at"] == comment["updated_at"],
             "INGRESS_EDITED")
    _require(created <= now < created + timedelta(seconds=config.ttl_seconds),
             "INGRESS_EXPIRED_OR_FUTURE")
    return ident, created


def parse_request(comment, config, now):
    """The only parser returning an executable ingress envelope."""
    return RequestEnvelope(*_request_fields(comment, config, now, load_config()))


def parse_new_request(comment, config, now):
    """New-repository individual candidate, *never* execution authority."""
    view = replace(load_config(), repositories=HISTORY_REPOSITORIES)
    envelope = RequestEnvelope(*_request_fields(comment, config, now, view))
    _require(envelope.request.repository not in EXECUTION_REPOSITORIES
             and envelope.authorization == "individual", "INGRESS_TARGET_NOT_ALLOWED")
    # Unlike old wire compatibility, the new route must be explicit.
    fields, _ = _body(comment, REQUEST_PREFIX)
    _require(fields.get("authorization") == "individual")
    return envelope


def _request_fields(comment, config, now, project_config):
    """Validate wire data without issuing a RequestEnvelope."""
    ident, created = _comment_metadata(comment, config, now)
    fields, digest = _body(comment, REQUEST_PREFIX)
    _require(REQUEST_REQUIRED <= fields.keys() <= REQUEST_REQUIRED | REQUEST_OPTIONAL)
    _require(fields["event"] in REQUEST_EVENTS and type(fields["apply"]) is bool)
    _require(fields.get("register", "none") == "none")
    _require(fields["kind"] in ("issue", "pr"))
    _require(fields["expected_status"] in STATUSES + ("clear",)
             and fields["expected_action"] in OWNER_ACTIONS + ("clear",)
             and fields["expected_category"] in CATEGORIES + ("clear",))
    _require(fields["repository"] in project_config.repositories
             and type(fields["number"]) is int and 0 < fields["number"] <= 2**31 - 1)
    _require(fields["expected_next_step_code"] in tuple(project_config.next_steps) + ("clear",))
    revision = _time(fields["expected_revision"])
    _require(revision <= created, "INGRESS_FUTURE_REVISION")
    event = fields["event"]
    next_step = fields.get("next_step_code")
    if event in OWNER_ACTIONS:
        _require(next_step == event)
    elif event == "complete":
        _require(next_step in (None, "clear"))
    else:
        _require(next_step in (None, event))
    resolved = fields.get("resolved_action")
    if "resolved_action" in fields:
        _require(resolved in OWNER_ACTIONS and resolved == fields["expected_action"])
    # Complete and owner-action replacement cannot clear a different prior
    # outstanding owner action without explicit, separately approved resolution.
    if fields["expected_action"] != "clear":
        if event == "complete" or event in OWNER_ACTIONS and event != fields["expected_action"]:
            _require(resolved == fields["expected_action"])
        elif event not in OWNER_ACTIONS and resolved is None:
            _require(next_step is None)
    agent = fields.get("reported_agent")
    if "reported_agent" in fields:
        _require(agent in AGENT_LABELS)
    if "next_step_code" in fields:
        _require(next_step is not None)
    authorization = fields.get("authorization", "individual")
    _require(authorization in ("individual", "standing"))
    args = {key: value for key, value in fields.items() if key not in ("reported_agent", "authorization")}
    try:
        req = Request(**args)
        _validate(project_config, req)
    except (ProjectError, TypeError, ValueError):
        raise IngressError("INGRESS_REQUEST_INVALID") from None
    return ident, digest, created, req, agent, authorization


def parse_approval(comment, config, now):
    ident, created = _comment_metadata(comment, config, now, approval=True)
    fields, _ = _body(comment, APPROVAL_PREFIX)
    _require(fields.keys() == {"request_id", "digest"})
    _require(_positive_id(fields["request_id"]) and fields["request_id"] != ident
             and isinstance(fields["digest"], str)
             and bool(re.fullmatch(r"[0-9a-f]{64}", fields["digest"])))
    return Approval(ident, fields["request_id"], fields["digest"], created)


def parse_recovery(comment, config, now):
    ident, created = _comment_metadata(comment, config, now, approval=True)
    fields, _ = _body(comment, RECOVERY_PREFIX)
    _require(fields.keys() == {"request_id", "digest", "decision"})
    _require(fields["decision"] == "abandon" and _positive_id(fields["request_id"])
             and fields["request_id"] != ident and isinstance(fields["digest"], str)
             and bool(re.fullmatch(r"[0-9a-f]{64}", fields["digest"])))
    return Recovery(ident, fields["request_id"], fields["digest"], created)


class _NoRedirect(urllib_request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise IngressError("INGRESS_REDIRECT")


class IngressClient:
    """Fixed REST endpoints; only GET with a supplied read credential."""
    def __init__(self, token, config, *, opener=None, now=None):
        _require(isinstance(config, IngressConfig))
        _require(isinstance(token, str) and bool(token) and not any(c.isspace() for c in token),
                 "INGRESS_TOKEN_REQUIRED")
        self.config = config
        self._token = token
        self._open = opener or urllib_request.build_opener(_NoRedirect()).open
        self._clock = now or (lambda: datetime.now(timezone.utc))
        self._repo_url = f"{API}/repos/{REPOSITORY}"
        self._issue_url = f"{self._repo_url}/issues/{config.issue_number}"
        # Worker enables this narrowly only for a parsed, single v2 grant.
        self.new_repository = None
        self.budget_observer = None

    def _parse_candidate(self, comment, now):
        try:
            return parse_request(comment, self.config, now)
        except IngressError:
            if self.new_repository is None:
                raise
            value = parse_new_request(comment, self.config, now)
            _require(value.request.repository == self.new_repository)
            return value

    def control_get(self, path):
        _require(re.fullmatch(r"repos/dj-kata/dev-workflow/(?:git/ref/heads/main|pulls/[1-9][0-9]*|commits/[a-f0-9]{40}|actions/runs/[1-9][0-9]*(?:/attempts/1/jobs\?per_page=100)?)", path))
        return self._get(f"{API}/{path}")

    def _now(self):
        value = self._clock()
        _require(isinstance(value, datetime) and value.tzinfo is not None)
        return value.astimezone(timezone.utc)

    def _get(self, url):
        # Call sites generate all URLs from pinned config and validated IDs;
        # no request body or response URL is ever followed.
        req = urllib_request.Request(url, method="GET", headers={
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        })
        try:
            with self._open(req, timeout=20) as response:
                _require(response.geturl() == url and response.status == 200,
                         "INGRESS_HTTP_INVALID")
                if self.budget_observer is not None:
                    self.budget_observer(response.headers)
                payload = response.read(MAX_RESPONSE_BYTES + 1)
            _require(len(payload) <= MAX_RESPONSE_BYTES, "INGRESS_RESPONSE_TOO_LARGE")
            return _load_json(payload.decode("utf-8", errors="strict"))
        except IngressError:
            raise
        except Exception:
            raise IngressError("INGRESS_REST_READ_FAILED") from None

    def get_issue(self):
        repo = self._get(self._repo_url)
        _require(type(repo) is dict and repo.get("id") == self.config.repository_id
                 and type(repo.get("id")) is int and repo.get("full_name") == REPOSITORY
                 and repo.get("private") is False and repo.get("default_branch") == "main"
                 and type(repo.get("owner")) is dict
                 and repo["owner"].get("id") == OWNER_ID and repo["owner"].get("login") == OWNER_LOGIN,
                 "INGRESS_REPOSITORY_MISMATCH")
        issue = self._get(self._issue_url)
        _require(type(issue) is dict and issue.get("id") == self.config.issue_id
                 and type(issue.get("id")) is int and issue.get("number") == self.config.issue_number
                 and type(issue.get("number")) is int and issue.get("repository_url") == self._repo_url
                 and issue.get("url") == self._issue_url and issue.get("state") == "open"
                 and "pull_request" not in issue, "INGRESS_ISSUE_MISMATCH")
        return issue

    def check_main_head(self, expected_sha):
        _require(isinstance(expected_sha, str) and bool(re.fullmatch(r"[0-9a-f]{40}", expected_sha)))
        url = f"{self._repo_url}/git/ref/heads/main"
        ref = self._get(url)
        _require(type(ref) is dict and ref.get("ref") == "refs/heads/main"
                 and ref.get("url") == f"{self._repo_url}/git/refs/heads/main"
                 and type(ref.get("object")) is dict and ref["object"].get("type") == "commit"
                 and ref["object"].get("sha") == expected_sha,
                 "INGRESS_STALE_MAIN")
        return expected_sha

    def completed_run_before(self, run_id, recovery_created_at):
        _require(_positive_id(run_id))
        run = self._get(f"{self._repo_url}/actions/runs/{run_id}")
        _require(type(run) is dict and run.get("id") == run_id
                 and run.get("path") == ".github/workflows/project-requests.yml"
                 and run.get("head_branch") == "main" and run.get("run_attempt") == 1
                 and type(run.get("repository")) is dict
                 and run["repository"].get("id") == self.config.repository_id
                 and run["repository"].get("full_name") == REPOSITORY
                 and run.get("status") == "completed"
                 and run.get("conclusion") in (
                     "success", "failure", "cancelled", "timed_out", "action_required",
                     "skipped", "stale", "startup_failure", "neutral")
                 and _time(run.get("updated_at")) < recovery_created_at,
                 "INGRESS_RUN_NOT_COMPLETED_BEFORE_RECOVERY")
        return True

    def get_comment(self, ident):
        _require(_positive_id(ident))
        result = self._get(f"{self._repo_url}/issues/comments/{ident}")
        _require(type(result) is dict and result.get("id") == ident
                 and type(result.get("id")) is int, "INGRESS_COMMENT_MISMATCH")
        return result

    def list_comments(self):
        before = self.get_issue()
        count = before.get("comments")
        _require(type(count) is int and 0 <= count < MAX_PAGES * 100,
                 "INGRESS_COMMENT_COUNT_INVALID")
        result = []
        seen = set()
        for page in range(1, MAX_PAGES + 1):
            values = self._get(f"{self._issue_url}/comments?per_page=100&page={page}")
            _require(type(values) is list and len(values) <= 100)
            for comment in values:
                _require(type(comment) is dict and _positive_id(comment.get("id"))
                         and comment["id"] not in seen, "INGRESS_PAGINATION_UNSTABLE")
                seen.add(comment["id"])
                result.append(comment)
            if len(values) < 100:
                # Two official count/identity reads plus unique IDs detect
                # common offset-pagination races. They cannot provide an
                # atomic snapshot (e.g. balanced deletion/insertion).
                after = self.get_issue()
                _require(type(after.get("comments")) is int
                         and after["comments"] == count == len(result),
                         "INGRESS_PAGINATION_UNSTABLE")
                self.comment_pages = page
                return tuple(result)
        raise IngressError("INGRESS_PAGINATION_LIMIT")

    def _candidates(self):
        comments = self.list_comments()
        now = self._now()
        requests = []
        approvals = {}
        for comment in comments:
            body = comment.get("body")
            if not isinstance(body, str):
                continue
            try:
                if body.startswith(REQUEST_PREFIX):
                    requests.append(self._parse_candidate(comment, now))
                elif body.startswith(APPROVAL_PREFIX):
                    approval = parse_approval(comment, self.config, now)
                    approvals.setdefault(approval.request_id, []).append(approval)
            except IngressError:
                continue
        return sorted(requests, key=lambda env: (env.created_at, env.comment_id)), approvals

    @staticmethod
    def _matching_approval(env, values):
        if len(values) != 1:
            return None
        approval = values[0]
        if approval.digest == env.digest and approval.created_at >= env.created_at:
            return approval
        return None

    def valid_requests(self):
        """Fresh valid requests; a conflicting authentic approval blocks both routes.

        Third-party and malformed comments cannot create an approval or a veto.
        This is only a parsed candidate list, never mutation authorization.
        """
        requests, approvals = self._candidates()
        return tuple(env for env in requests if not approvals.get(env.comment_id)
                     or self._matching_approval(env, approvals[env.comment_id]) is not None)

    def approved_requests(self, policy=None):
        # Standing policy decisions belong to the independently reviewed
        # controller; never infer or execute them here.
        _require(policy is None, "INGRESS_POLICY_DISABLED")
        requests, approvals = self._candidates()
        result = []
        for env in requests:
            if env.authorization != "individual":
                continue
            approval = self._matching_approval(env, approvals.get(env.comment_id, ()))
            if approval is not None:
                result.append((env, approval))
        return tuple(result)

    def recovery_requests(self):
        """Direct owner abandonment of uncertain ledger state, never apply."""
        comments = self.list_comments()
        now = self._now()
        requests = {}
        for comment in comments:
            body = comment.get("body")
            if not isinstance(body, str) or not body.startswith(RECOVERY_PREFIX):
                continue
            try:
                recovery = parse_recovery(comment, self.config, now)
                requests.setdefault(recovery.request_id, []).append(recovery)
            except IngressError:
                continue
        return tuple(sorted((values[0] for values in requests.values() if len(values) == 1),
                            key=lambda value: (value.created_at, value.comment_id)))

    def revalidate_recovery(self, recovery):
        _require(isinstance(recovery, Recovery))
        _require(recovery in self.recovery_requests(), "INGRESS_RECOVERY_CHANGED")
        _require(parse_recovery(self.get_comment(recovery.comment_id), self.config,
                                self._now()) == recovery, "INGRESS_RECOVERY_CHANGED")
        return recovery

    def revalidate_request(self, env):
        _require(isinstance(env, RequestEnvelope))
        _require(env in self.valid_requests(), "INGRESS_REQUEST_CHANGED")
        _require(parse_request(self.get_comment(env.comment_id), self.config, self._now()) == env,
                 "INGRESS_REQUEST_CHANGED")
        return env.request

    def revalidate(self, env, approval):
        _require(isinstance(env, RequestEnvelope) and isinstance(approval, Approval))
        _require((env, approval) in self.approved_requests(), "INGRESS_APPROVAL_CHANGED")
        # Direct GET detects disappearance or edits since enumeration.
        # This is not an atomic transaction; executor still validates state.
        request_comment = self.get_comment(env.comment_id)
        approval_comment = self.get_comment(approval.comment_id)
        now = self._now()
        _require(self._parse_candidate(request_comment, now) == env
                 and parse_approval(approval_comment, self.config, now) == approval,
                 "INGRESS_APPROVAL_CHANGED")
        return env.request
