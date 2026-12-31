"""Minimal official Projects v2 client; no secrets or raw API data in diagnostics."""

import json
import os
import re
import socket
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from types import MappingProxyType

API_URL = "https://api.github.com/graphql"
CONFIG_PATH = Path(__file__).with_name("project_config.json")
MAX_PAGES = 1000

# Recognition never implies authority. Expanding project_config.json alone
# cannot opt a repository into a scan, registration, repair or mutation.
REPOSITORY_IDS = MappingProxyType({
    "dj-kata/dev-workflow": 1513457188,
    "dj-kata/sdvx_helper": 686557275,
    "dj-kata/stream_helper_core": 1502753316,
    "dj-kata/inf_daken_counter_obsw": 612624392,
})
HISTORY_REPOSITORIES = tuple(REPOSITORY_IDS)
EXECUTION_REPOSITORIES = ("dj-kata/dev-workflow", "dj-kata/sdvx_helper")


class ProjectError(Exception):
    """Only fixed, public-safe codes; never attach raw server responses."""

    def __init__(self, code, exit_code=1):
        super().__init__(code)
        self.code = code
        self.exit_code = exit_code


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class GraphQLClient:
    def __init__(self, token, *, opener=None, sleep=time.sleep, attempts=3):
        if not isinstance(token, str) or not token or any(c.isspace() for c in token):
            raise ProjectError("TOKEN_MISSING_OR_INVALID", 3)
        self._token = token
        self._opener = opener or urllib.request.build_opener(_NoRedirect())
        self._sleep = sleep
        self._attempts = attempts
        self.budget_observer = None
        self._mutation_dispatch = None

    @classmethod
    def from_env(cls):
        return cls(os.environ.get("PROJECT_TOKEN", ""))

    def call(self, query, variables, *, mutation=False):
        # All built-in queries are explicit operation documents. A caller
        # must not accidentally apply the read-retry policy to a mutation.
        if not isinstance(query, str) or not query.lstrip().startswith(
                "mutation " if mutation else "query "):
            raise ProjectError("API_OPERATION_INVALID", 2)
        # Mutations are never retried on uncertain response. Caller re-reads.
        attempts = 1 if mutation else self._attempts
        for attempt in range(attempts):
            transient = False
            delay = min(2 ** attempt, 4)
            request = urllib.request.Request(
                API_URL, data=json.dumps({"query": query, "variables": variables}).encode(),
                headers={"Authorization": "Bearer " + self._token,
                         "Accept": "application/vnd.github+json",
                         "Content-Type": "application/json",
                         "User-Agent": "dev-workflow-project-automation"},
                method="POST",
            )
            try:
                # For the B1 adapter, mark the irreversible uncertainty
                # boundary *before* transport entry. Opening can send and
                # then throw; a missing response is not proof of no send.
                if mutation and self._mutation_dispatch is not None:
                    self._mutation_dispatch()
                with self._opener.open(request, timeout=15) as response:
                    if self.budget_observer is not None:
                        self.budget_observer(response.headers)
                    raw = response.read(16 * 1024 * 1024 + 1)
                    if len(raw) > 16 * 1024 * 1024:
                        raise ProjectError("API_RESPONSE_INVALID")
                    payload = json.loads(raw)
                if not isinstance(payload, dict):
                    raise ProjectError("API_RESPONSE_INVALID")
                if payload.get("errors"):
                    errors = payload["errors"]
                    if not isinstance(errors, list):
                        raise ProjectError("API_RESPONSE_INVALID")
                    types = {e.get("type") for e in errors if isinstance(e, dict)}
                    if "RATE_LIMITED" in types:
                        # No reset information: do not hammer the API.
                        raise ProjectError("API_RATE_LIMIT")
                    elif types & {"FORBIDDEN", "UNAUTHORIZED", "INSUFFICIENT_SCOPES"}:
                        raise ProjectError("API_PERMISSION", 3)
                    else:
                        raise ProjectError("API_GRAPHQL_ERROR")
                elif isinstance(payload.get("data"), dict):
                    return payload["data"]
                else:
                    raise ProjectError("API_RESPONSE_INVALID")
            except urllib.error.HTTPError as exc:
                code = exc.code
                # GitHub may use 403 for rate limits, but not ordinary permission denial.
                limited = code == 429 or (code == 403 and (
                    exc.headers.get("Retry-After") is not None
                    or exc.headers.get("X-RateLimit-Remaining") == "0"))
                if limited or 500 <= code <= 599:
                    value = exc.headers.get("Retry-After", "")
                    # Respect the server's backoff; if beyond our bounded
                    # wait budget, stop instead of retrying earlier.
                    if value:
                        if not value.isdecimal() or len(value) > 2 or int(value) > 10:
                            raise ProjectError("API_RATE_LIMIT") from None
                        delay = max(delay, int(value))
                    elif limited:
                        raise ProjectError("API_RATE_LIMIT") from None
                    transient = True
                elif code in (401, 403, 404):
                    raise ProjectError("API_PERMISSION", 3) from None
                else:
                    raise ProjectError("API_HTTP_ERROR") from None
            except (urllib.error.URLError, socket.timeout, TimeoutError, OSError):
                transient = True
            except (ValueError, TypeError):
                raise ProjectError("API_RESPONSE_INVALID") from None
            if transient and attempt + 1 < attempts:
                self._sleep(delay)
                continue
            raise ProjectError("API_TEMPORARY_FAILURE")
        raise ProjectError("API_TEMPORARY_FAILURE")


@dataclass(frozen=True)
class Config:
    owner: str
    project_number: int
    repositories: tuple
    fields: dict = field(repr=False)
    next_steps: dict = field(repr=False)


def load_config():
    try:
        raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        if (set(raw) != {"owner", "project_number", "repositories", "fields", "next_steps"}
                or raw["owner"] != "dj-kata" or raw["project_number"] != 2
                or not isinstance(raw["repositories"], list)
                or tuple(raw["repositories"]) != EXECUTION_REPOSITORIES
                or any(not isinstance(v, str) or not re.fullmatch(
                           re.escape(raw["owner"]) + r"/[A-Za-z0-9_.-]+", v)
                       for v in raw["repositories"])
                or len(set(raw["repositories"])) != len(raw["repositories"])):
            raise ValueError
        if set(raw["fields"]) != {"status", "category", "action", "next_step", "target"}:
            raise ValueError
        required = {"status": {"todo", "in_progress", "done"}, "category": {"theme", "task"},
                    "action": {"review", "verification", "decision", "setup"},
                    "target": {"now", "candidate"}}
        names = set()
        for key, spec in raw["fields"].items():
            name = spec["name"]
            if not isinstance(name, str) or not name or name in names:
                raise ValueError
            names.add(name)
            if key == "next_step":
                if set(spec) != {"name", "type"} or spec["type"] != "TEXT":
                    raise ValueError
            else:
                opts = spec["options"]
                if (set(spec) != {"name", "type", "options"} or spec["type"] != "SINGLE_SELECT"
                        or set(opts) != required[key]
                        or any(not isinstance(v, str) or not v for v in opts.values())
                        or len(set(opts.values())) != len(opts)):
                    raise ValueError
        if (not isinstance(raw["next_steps"], dict) or not raw["next_steps"]
                or "clear" in raw["next_steps"]
                or any(not isinstance(v, str) or not v or len(v) > 120 or "\n" in v
                       for v in raw["next_steps"].values())
                or len(set(raw["next_steps"].values())) != len(raw["next_steps"])):
            raise ValueError
        field_specs = {k: MappingProxyType({**spec, **({"options": MappingProxyType(spec["options"])}
                          if "options" in spec else {})}) for k, spec in raw["fields"].items()}
        return Config(raw["owner"], raw["project_number"], tuple(raw["repositories"]),
                      MappingProxyType(field_specs), MappingProxyType(raw["next_steps"]))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise ProjectError("CENTRAL_CONFIG_INVALID", 2) from None


def _object(value):
    if not isinstance(value, dict):
        raise ProjectError("API_RESPONSE_INVALID")
    return value


def _get(value, key):
    obj = _object(value)
    if key not in obj:
        raise ProjectError("API_RESPONSE_INVALID")
    return obj[key]


def _string(value):
    if not isinstance(value, str) or not value:
        raise ProjectError("API_RESPONSE_INVALID")
    return value


def _bool(value):
    if type(value) is not bool:
        raise ProjectError("API_RESPONSE_INVALID")
    return value


def _pages(fetch):
    cursor = None
    seen = set()
    for _ in range(MAX_PAGES):
        connection = _object(fetch(cursor))
        nodes = _get(connection, "nodes")
        if not isinstance(nodes, list):
            raise ProjectError("API_RESPONSE_INVALID")
        for node in nodes:
            # Null nodes can hide a target or field. Do not silently ignore.
            yield _object(node)
        info = _object(_get(connection, "pageInfo"))
        if not _bool(_get(info, "hasNextPage")):
            return
        cursor = _string(_get(info, "endCursor"))
        if cursor in seen or not nodes:
            raise ProjectError("API_PAGINATION_INVALID")
        seen.add(cursor)
    raise ProjectError("API_PAGINATION_LIMIT")


@dataclass(frozen=True, repr=False)
class Field:
    id: str
    type: str
    options: dict


@dataclass(frozen=True, repr=False)
class ProjectSchema:
    id: str
    fields: dict


@dataclass(frozen=True, repr=False)
class Content:
    id: str
    repository: str
    number: int
    kind: str
    revision: str
    state: str
    reason: str | None = None
    merged: bool = False
    has_parent: bool = False
    subissues: int = 0
    completed_subissues: int = 0
    reopened_at: str | None = None
    parent_content_id: str | None = None

    @property
    def complete(self):
        return (self.state == "CLOSED" and self.reason == "COMPLETED" if self.kind == "issue"
                else self.state == "MERGED" and self.merged)

    @property
    def open(self):
        return self.state == "OPEN" and not self.merged


@dataclass(frozen=True, repr=False)
class Registered:
    id: str
    content: Content | None
    archived: bool


@dataclass(frozen=True, repr=False)
class Item:
    id: str
    content_id: str
    revision: str
    values: dict
    repository: str | None = None


CONTENT_FRAGMENT = """
__typename
... on Issue { id number updatedAt issueState:state stateReason parent { id repository {nameWithOwner isPrivate databaseId owner { login } visibility} }
  subIssuesSummary { total completed }
  timelineItems(last:1,itemTypes:[REOPENED_EVENT]) { nodes {... on ReopenedEvent {createdAt}} }
  repository { nameWithOwner isPrivate databaseId owner { login } visibility } }
... on PullRequest { id number updatedAt prState:state merged
  timelineItems(last:1,itemTypes:[REOPENED_EVENT]) { nodes {... on ReopenedEvent {createdAt}} }
  repository { nameWithOwner isPrivate databaseId owner { login } visibility } }
"""
PROJECT_QUERY = """query Project($owner:String!,$number:Int!) {
  user(login:$owner) { login projectV2(number:$number) { id number } }
}"""
FIELDS_QUERY = """query Fields($project:ID!,$cursor:String) {
  node(id:$project) { ... on ProjectV2 { id fields(first:50,after:$cursor) {
    nodes { __typename ... on ProjectV2FieldCommon {id name dataType}
      ... on ProjectV2SingleSelectField { options {id name} } }
    pageInfo {hasNextPage endCursor}
  } } }
}"""
CONTENT_QUERY = """query Content($owner:String!,$name:String!,$number:Int!) {
  repository(owner:$owner,name:$name) { nameWithOwner isPrivate databaseId owner { login } visibility issueOrPullRequest(number:$number) {""" + CONTENT_FRAGMENT + """}
  }
}"""
_REGISTRATION_HISTORY_FIELDS = """{
    updatedAt
    nodes { __typename
      ... on AddedToProjectV2Event { id createdAt project {id} }
      ... on RemovedFromProjectV2Event { id createdAt project {id} }
    }
    pageInfo { hasNextPage endCursor }
  }"""
REGISTRATION_HISTORY_QUERY = """query RegistrationHistory($content:ID!,$cursor:String) {
  node(id:$content) { __typename
    ... on Issue { id updatedAt
      issueHistory:timelineItems(first:50,after:$cursor,itemTypes:[ADDED_TO_PROJECT_V2_EVENT,REMOVED_FROM_PROJECT_V2_EVENT])
      """ + _REGISTRATION_HISTORY_FIELDS + """ }
    ... on PullRequest { id updatedAt
      prHistory:timelineItems(first:50,after:$cursor,itemTypes:[ADDED_TO_PROJECT_V2_EVENT,REMOVED_FROM_PROJECT_V2_EVENT])
      """ + _REGISTRATION_HISTORY_FIELDS + """ }
  }
}"""
CONTENT_ITEMS_QUERY = """query ContentItems($content:ID!,$cursor:String) {
  node(id:$content) { __typename
    ... on Issue { id projectItems(first:50,after:$cursor,includeArchived:true) {
        nodes {id isArchived project{id}} pageInfo{hasNextPage endCursor} } }
    ... on PullRequest { id projectItems(first:50,after:$cursor,includeArchived:true) {
        nodes {id isArchived project{id}} pageInfo{hasNextPage endCursor} } }
  }
}"""
ITEMS_QUERY = """query Items($project:ID!,$cursor:String) {
  node(id:$project) { ... on ProjectV2 { id items(first:50,after:$cursor) {
    nodes { id isArchived content {""" + CONTENT_FRAGMENT + """} }
    pageInfo {hasNextPage endCursor}
  } } }
}"""
ITEM_QUERY = """query Item($item:ID!,$cursor:String) {
  node(id:$item) { ... on ProjectV2Item { id updatedAt isArchived project {id}
    content {__typename ... on Issue{id} ... on PullRequest{id}}
    fieldValues(first:50,after:$cursor) { nodes {
      __typename
      ... on ProjectV2ItemFieldSingleSelectValue {optionId field {... on ProjectV2FieldCommon{id}}}
      ... on ProjectV2ItemFieldTextValue {text field {... on ProjectV2FieldCommon{id}}}
    } pageInfo {hasNextPage endCursor} }
  } }
}"""
ADD_QUERY = """mutation Add($input:AddProjectV2ItemByIdInput!) {
  addProjectV2ItemById(input:$input) {item{id}}
}"""
UPDATE_QUERY = """mutation Update($input:UpdateProjectV2ItemFieldValueInput!) {
  updateProjectV2ItemFieldValue(input:$input) {projectV2Item{id}}
}"""
CLEAR_QUERY = """mutation Clear($input:ClearProjectV2ItemFieldValueInput!) {
  clearProjectV2ItemFieldValue(input:$input) {projectV2Item{id}}
}"""


def _verify_public_repo(raw, name):
    if (name not in REPOSITORY_IDS or _get(raw, "nameWithOwner") != name
            or _get(raw, "isPrivate") is not False or _get(raw, "visibility") != "PUBLIC"
            or _get(_get(raw, "owner"), "login") != "dj-kata"
            or type(_get(raw, "databaseId")) is not int
            or raw["databaseId"] != REPOSITORY_IDS[name]):
        raise ProjectError("TARGET_NOT_AVAILABLE", 3)


class ProjectAPI:
    _read_scope = EXECUTION_REPOSITORIES

    def __init__(self, client, config=None):
        self.client = client
        self.config = config or load_config()
        if (self.config.owner != "dj-kata" or self.config.project_number != 2
                or self.config.repositories != EXECUTION_REPOSITORIES):
            raise ProjectError("CENTRAL_CONFIG_INVALID", 2)
        self._schema = None

    def _check_schema(self, schema):
        if self._schema is None or schema != self._schema:
            raise ProjectError("PROJECT_SCHEMA_CHANGED", 4)

    def resolve(self):
        data = self.client.call(PROJECT_QUERY, {"owner": self.config.owner,
                                                "number": self.config.project_number})
        user = _get(data, "user")
        if user is None:
            raise ProjectError("PROJECT_UNAVAILABLE", 3)
        project = _get(user, "projectV2")
        if (project is None or _get(user, "login") != self.config.owner
                or _get(project, "number") != self.config.project_number):
            raise ProjectError("PROJECT_UNAVAILABLE", 3)
        pid = _string(_get(project, "id"))

        def fetch(cursor):
            node = _get(self.client.call(FIELDS_QUERY, {"project": pid, "cursor": cursor}), "node")
            if _get(node, "id") != pid:
                raise ProjectError("PROJECT_CHANGED", 4)
            return _get(node, "fields")

        found = list(_pages(fetch))
        fields = {}
        ids = set()
        for key, spec in self.config.fields.items():
            matches = [f for f in found if _get(f, "name") == spec["name"]]
            if len(matches) != 1:
                raise ProjectError("FIELD_MISSING_OR_AMBIGUOUS", 2)
            raw = matches[0]
            fid = _string(_get(raw, "id"))
            if fid in ids or _get(raw, "dataType") != spec["type"]:
                raise ProjectError("FIELD_TYPE_OR_ID_INVALID", 2)
            ids.add(fid)
            options = {}
            if spec["type"] == "SINGLE_SELECT":
                opts = _get(raw, "options")
                if not isinstance(opts, list):
                    raise ProjectError("FIELD_OPTION_INVALID", 2)
                for option_code, name in spec["options"].items():
                    values = [o for o in opts if _get(o, "name") == name]
                    if len(values) != 1:
                        raise ProjectError("FIELD_OPTION_MISSING_OR_AMBIGUOUS", 2)
                    options[option_code] = _string(_get(values[0], "id"))
                if len(set(options.values())) != len(options):
                    raise ProjectError("FIELD_OPTION_INVALID", 2)
            fields[key] = Field(fid, spec["type"], MappingProxyType(options))
        self._schema = ProjectSchema(pid, MappingProxyType(fields))
        return self._schema

    def _content(self, raw):
        if raw is None or _get(raw, "__typename") not in ("Issue", "PullRequest"):
            return None
        rep = _get(raw, "repository")
        name = _string(_get(rep, "nameWithOwner"))
        if _bool(_get(rep, "isPrivate")) or name not in self._read_scope:
            return None
        _verify_public_repo(rep, name)
        kind = "issue" if _get(raw, "__typename") == "Issue" else "pr"
        number = _get(raw, "number")
        if type(number) is not int or not 0 < number <= 2**31 - 1:
            raise ProjectError("API_RESPONSE_INVALID")
        state = _get(raw, "issueState" if kind == "issue" else "prState")
        if state not in (("OPEN", "CLOSED") if kind == "issue" else ("OPEN", "CLOSED", "MERGED")):
            raise ProjectError("API_RESPONSE_INVALID")
        reason = parent_content_id = None
        merged = has_parent = False
        count = completed = 0
        if kind == "issue":
            reason = _get(raw, "stateReason")
            if reason is not None and not isinstance(reason, str):
                raise ProjectError("API_RESPONSE_INVALID")
            parent = _get(raw, "parent")
            has_parent = parent is not None
            if has_parent:
                parent_id = _string(_get(parent, "id"))
                parent_repo = _get(parent, "repository")
                if (not _bool(_get(parent_repo, "isPrivate"))
                        and _get(parent_repo, "nameWithOwner") in EXECUTION_REPOSITORIES):
                    # Keep the old parent projection even for historical reads.
                    _verify_public_repo(parent_repo, parent_repo["nameWithOwner"])
                    parent_content_id = parent_id
            summary = _get(raw, "subIssuesSummary")
            count = _get(summary, "total")
            completed = _get(summary, "completed")
            if (type(count) is not int or type(completed) is not int
                    or not 0 <= completed <= count):
                raise ProjectError("API_RESPONSE_INVALID")
        else:
            merged = _bool(_get(raw, "merged"))
            if merged != (state == "MERGED"):
                raise ProjectError("API_RESPONSE_INVALID")
        events = _get(_get(raw, "timelineItems"), "nodes")
        if not isinstance(events, list) or len(events) > 1:
            raise ProjectError("API_RESPONSE_INVALID")
        reopened_at = _string(_get(events[0], "createdAt")) if events else None
        return Content(_string(_get(raw, "id")), name, number, kind,
                       _string(_get(raw, "updatedAt")), state, reason, merged, has_parent,
                       count, completed, reopened_at, parent_content_id)

    def content(self, repository, number, kind):
        if (repository not in self._read_scope or type(number) is not int
                or not 0 < number <= 2**31 - 1 or kind not in ("issue", "pr")):
            raise ProjectError("TARGET_NOT_ALLOWED", 2)
        owner, name = repository.split("/")
        result = _get(self.client.call(CONTENT_QUERY, {"owner": owner, "name": name,
                                                        "number": number}), "repository")
        if result is None or _get(result, "nameWithOwner") != repository or _bool(_get(result, "isPrivate")):
            raise ProjectError("TARGET_NOT_AVAILABLE", 3)
        _verify_public_repo(result, repository)
        content = self._content(_get(result, "issueOrPullRequest"))
        if (content is None or content.repository != repository
                or content.number != number or content.kind != kind):
            raise ProjectError("CONTENT_KIND_OR_ID_MISMATCH", 2)
        return content

    def items(self, schema):
        """Enumerate one fixed project. Private/non-allowlisted content is redacted."""
        self._check_schema(schema)

        def fetch(cursor):
            node = _get(self.client.call(ITEMS_QUERY, {"project": schema.id, "cursor": cursor}), "node")
            if _get(node, "id") != schema.id:
                raise ProjectError("PROJECT_CHANGED", 4)
            return _get(node, "items")

        seen = set()
        for raw in _pages(fetch):
            item_id = _string(_get(raw, "id"))
            if item_id in seen:
                raise ProjectError("DUPLICATE_PROJECT_ITEM", 4)
            seen.add(item_id)
            yield Registered(item_id, self._content(_get(raw, "content")),
                             _bool(_get(raw, "isArchived")))

    def find(self, schema, content):
        # For a single update, query only the target's project memberships,
        # rather than enumerate unrelated entries from the private dashboard.
        self._check_schema(schema)
        if content.repository not in self._read_scope:
            raise ProjectError("TARGET_NOT_ALLOWED", 2)

        def fetch(cursor):
            node = _get(self.client.call(CONTENT_ITEMS_QUERY, {
                "content": content.id, "cursor": cursor}), "node")
            if (_get(node, "id") != content.id
                    or _get(node, "__typename") != ("Issue" if content.kind == "issue" else "PullRequest")):
                raise ProjectError("CONTENT_CHANGED", 4)
            return _get(node, "projectItems")

        found = []
        seen = set()
        for raw in _pages(fetch):
            item_id = _string(_get(raw, "id"))
            if item_id in seen:
                raise ProjectError("DUPLICATE_PROJECT_ITEM", 4)
            seen.add(item_id)
            if _get(_get(raw, "project"), "id") == schema.id:
                found.append(Registered(item_id, content, _bool(_get(raw, "isArchived"))))
        if len(found) > 1 or (found and found[0].archived):
            raise ProjectError("DUPLICATE_OR_ARCHIVED_ITEM", 4)
        return found[0] if found else None

    def require_fresh_registration(self, schema, content):
        """Fail closed on visible prior membership or ambiguous history.

        Only target content, event type, opaque IDs, and timestamps are read.
        Absence of visible history is not proof of complete visibility; actual
        permissions/event coverage must be checked before enabling operation.
        """
        self._check_schema(schema)
        if content.repository not in self.config.repositories or content.kind not in ("issue", "pr"):
            raise ProjectError("TARGET_NOT_ALLOWED", 2)
        expected_type = "Issue" if content.kind == "issue" else "PullRequest"
        key = "issueHistory" if content.kind == "issue" else "prHistory"
        timeline_revision = None

        def timestamp(value):
            if (not isinstance(value, str)
                    or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z", value)):
                raise ProjectError("REGISTRATION_HISTORY_AMBIGUOUS", 4)
            try:
                return datetime.fromisoformat(value[:-1] + "+00:00")
            except ValueError:
                raise ProjectError("REGISTRATION_HISTORY_AMBIGUOUS", 4) from None

        def fetch(cursor):
            nonlocal timeline_revision
            node = _get(self.client.call(REGISTRATION_HISTORY_QUERY, {
                "content": content.id, "cursor": cursor}), "node")
            if (_get(node, "__typename") != expected_type or _get(node, "id") != content.id
                    or _get(node, "updatedAt") != content.revision):
                raise ProjectError("CONTENT_CHANGED", 4)
            history = _object(_get(node, key))
            # Require even a terminal page's cursor field to be present.
            # A malformed response must not be mistaken for empty history.
            info = _object(_get(history, "pageInfo"))
            end_cursor = _get(info, "endCursor")
            if end_cursor is not None:
                _string(end_cursor)
            revision = timestamp(_get(history, "updatedAt"))
            if timeline_revision is not None and revision != timeline_revision:
                raise ProjectError("REGISTRATION_HISTORY_CHANGED", 4)
            timeline_revision = revision
            return history

        seen = set()
        for event in _pages(fetch):
            if _get(event, "__typename") not in ("AddedToProjectV2Event", "RemovedFromProjectV2Event"):
                raise ProjectError("REGISTRATION_HISTORY_AMBIGUOUS", 4)
            event_id = _string(_get(event, "id"))
            if event_id in seen:
                raise ProjectError("REGISTRATION_HISTORY_AMBIGUOUS", 4)
            seen.add(event_id)
            timestamp(_get(event, "createdAt"))
            project = _get(event, "project")
            if project is None:
                # Inaccessible/deleted project cannot prove this event was
                # unrelated to our dashboard. Do not expose its identity.
                raise ProjectError("REGISTRATION_HISTORY_AMBIGUOUS", 4)
            if _string(_get(project, "id")) == schema.id:
                raise ProjectError("REGISTRATION_HISTORY_EXISTS", 4)

    def read_item(self, schema, registered):
        self._check_schema(schema)
        if (registered.archived or registered.content is None
                or registered.content.repository not in self._read_scope):
            raise ProjectError("ITEM_NOT_ELIGIBLE", 4)
        revision = None

        def fetch(cursor):
            nonlocal revision
            node = _get(self.client.call(ITEM_QUERY, {"item": registered.id, "cursor": cursor}), "node")
            if (node is None or _get(node, "id") != registered.id or _bool(_get(node, "isArchived"))
                    or _get(_get(node, "project"), "id") != schema.id
                    or _get(_get(node, "content"), "id") != registered.content.id
                    or _get(_get(node, "content"), "__typename") != (
                        "Issue" if registered.content.kind == "issue" else "PullRequest")):
                raise ProjectError("ITEM_CHANGED", 4)
            current_revision = _string(_get(node, "updatedAt"))
            if revision is not None and current_revision != revision:
                raise ProjectError("ITEM_CHANGED", 4)
            revision = current_revision
            return _get(node, "fieldValues")

        values = {key: None for key in schema.fields}
        by_id = {f.id: key for key, f in schema.fields.items()}
        seen = set()
        for raw in _pages(fetch):
            kind = _get(raw, "__typename")
            if kind not in ("ProjectV2ItemFieldSingleSelectValue", "ProjectV2ItemFieldTextValue"):
                continue
            key = by_id.get(_get(_get(raw, "field"), "id"))
            if key is None:
                continue
            if key in seen:
                raise ProjectError("DUPLICATE_FIELD_VALUE", 4)
            seen.add(key)
            spec = schema.fields[key]
            if kind == "ProjectV2ItemFieldSingleSelectValue" and spec.type == "SINGLE_SELECT":
                # Keep exact IDs even for unrecognized/manual options. No guessing.
                values[key] = _string(_get(raw, "optionId"))
            elif kind == "ProjectV2ItemFieldTextValue" and spec.type == "TEXT":
                val = _get(raw, "text")
                if not isinstance(val, str):
                    raise ProjectError("API_RESPONSE_INVALID")
                values[key] = val or None
            else:
                raise ProjectError("FIELD_VALUE_TYPE_CHANGED", 4)
        return Item(registered.id, registered.content.id, revision, MappingProxyType(values),
                    registered.content.repository)

    def _mutate(self, query, variables, operation, result_key, expected_id=None):
        result = self.client.call(query, {"input": variables}, mutation=True)
        found = _string(_get(_get(_get(result, operation), result_key), "id"))
        if expected_id is not None and found != expected_id:
            raise ProjectError("MUTATION_ID_MISMATCH", 4)
        return found

    def add(self, schema, content):
        self._check_schema(schema)
        if content.repository not in self.config.repositories:
            raise ProjectError("TARGET_NOT_ALLOWED", 2)
        return self._mutate(ADD_QUERY, {"projectId": schema.id, "contentId": content.id},
                            "addProjectV2ItemById", "item")

    def _writable(self, item, key):
        return item.repository in EXECUTION_REPOSITORIES

    def write_field(self, schema, item, key, value):
        self._check_schema(schema)
        if key not in ("status", "category", "action", "next_step"):
            raise ProjectError("FIELD_NOT_WRITABLE", 2)
        if not self._writable(item, key):
            raise ProjectError("TARGET_NOT_ALLOWED", 2)
        spec = schema.fields[key]
        variables = {"projectId": schema.id, "itemId": item.id, "fieldId": spec.id}
        if value is None:
            return self._mutate(CLEAR_QUERY, variables, "clearProjectV2ItemFieldValue",
                                "projectV2Item", item.id)
        if spec.type == "SINGLE_SELECT" and value in spec.options.values():
            variables["value"] = {"singleSelectOptionId": value}
        elif spec.type == "TEXT" and key == "next_step" and value in self.config.next_steps.values():
            variables["value"] = {"text": value}
        else:
            raise ProjectError("FIELD_VALUE_NOT_ALLOWED", 2)
        return self._mutate(UPDATE_QUERY, variables, "updateProjectV2ItemFieldValue",
                            "projectV2Item", item.id)


class HistoryProjectAPI(ProjectAPI):
    """P10 only: current observation for a single bound historical target."""
    _read_scope = HISTORY_REPOSITORIES

    def _reject(self, *args, **kwargs):
        raise ProjectError("TARGET_NOT_ALLOWED", 2)

    items = require_fresh_registration = add = write_field = _mutate = _reject


class IndividualProjectAPI(ProjectAPI):
    """One new repository, one approved existing content; no generic scan/add."""
    def __init__(self, client, request, guard, config=None):
        super().__init__(client, config)
        repo = request.repository
        if (repo not in HISTORY_REPOSITORIES or repo in EXECUTION_REPOSITORIES
                or request.kind not in ("issue", "pr") or request.register != "none"
                or request.category is not None or request.retry_partial
                or not callable(guard)):
            raise ProjectError("TARGET_NOT_ALLOWED", 2)
        self._request = request
        self._guard = guard
        self._read_scope = (repo,)
        self.config = replace(self.config, repositories=(repo,))
        self._registered = None
        self._last_item = None
        self._write_armed = False
        self._closed = False
        self._dispatch_started = 0
        self._responses_checked = 0

    def seal_mutations(self):
        """Disable this capability, preserving monotonic transport evidence."""
        self._closed = True
        return self._dispatch_started, self._responses_checked

    def _begin_dispatch(self):
        if self._closed or not self._write_armed:
            self._reject()
        self._dispatch_started += 1

    def _reject(self, *args, **kwargs):
        raise ProjectError("TARGET_NOT_ALLOWED", 2)

    items = require_fresh_registration = add = _reject

    def content(self, repository, number, kind):
        if (repository, number, kind) != (self._request.repository,
                                          self._request.number, self._request.kind):
            self._reject()
        return super().content(repository, number, kind)

    def find(self, schema, content):
        if (content.repository, content.number, content.kind) != (
                self._request.repository, self._request.number, self._request.kind):
            self._reject()
        result = super().find(schema, content)
        if self._registered is not None and (result is None
                or result.id != self._registered.id
                or result.content.id != self._registered.content.id):
            self._reject()
        if result is not None:
            self._registered = result
        return result

    def read_item(self, schema, registered):
        if self._registered is None or registered.id != self._registered.id or (
                registered.content != self._registered.content):
            self._reject()
        item = super().read_item(schema, registered)
        self._last_item = item
        return item

    def _writable(self, item, key):
        return bool(not self._closed and self._request.apply and item == self._last_item
                    and item.repository == self._request.repository
                    and key in ("status", "action", "next_step"))

    def write_field(self, schema, item, key, value):
        if not self._writable(item, key):
            self._reject()
        self._guard()
        self._write_armed = True
        try:
            return super().write_field(schema, item, key, value)
        finally:
            self._write_armed = False
            self._last_item = None

    def _mutate(self, query, variables, operation, result_key, expected_id=None):
        if self._closed or not self._write_armed or query not in (UPDATE_QUERY, CLEAR_QUERY):
            self._reject()
        if type(self.client) is GraphQLClient:
            # Only the concrete transport proves the boundary at open().
            # Any other transport is conservatively treated as possibly
            # sent before its mutation method is called.
            if self.client._mutation_dispatch is not None:
                self._reject()
            self.client._mutation_dispatch = self._begin_dispatch
            try:
                result = super()._mutate(query, variables, operation, result_key, expected_id)
            finally:
                self.client._mutation_dispatch = None
        else:
            self._begin_dispatch()
            result = super()._mutate(query, variables, operation, result_key, expected_id)
        self._responses_checked += 1
        return result
