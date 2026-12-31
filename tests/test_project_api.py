import io
import json
import socket
import unittest
import urllib.error
from unittest.mock import Mock, patch

from tools.project_api import (GraphQLClient, ProjectAPI, ProjectError,
                               load_config)


def page(nodes, *, next_cursor=None):
    return {"nodes": nodes, "pageInfo": {"hasNextPage": next_cursor is not None,
                                         "endCursor": next_cursor}}


def repository_info(repo, private=False):
    return {"nameWithOwner": repo, "isPrivate": private,
            "owner": {"login": "dj-kata"}, "visibility": "PRIVATE" if private else "PUBLIC",
            "databaseId": {"dj-kata/sdvx_helper": 686557275,
                           "dj-kata/dev-workflow": 1513457188}.get(repo, 999)}


def content(kind="issue", *, state="OPEN", reason=None, revision="2026-12-27T00:00:01Z",
            parent=False, private=False, repo="dj-kata/sdvx_helper", reopened=None):
    base = {"__typename": "Issue" if kind == "issue" else "PullRequest", "id": "C1",
            "number": 7, "updatedAt": revision,
            ("issueState" if kind == "issue" else "prState"): state,
            "repository": repository_info(repo, private),
            "timelineItems": {"nodes": [{"createdAt": reopened}] if reopened else []}}
    if kind == "issue":
        base.update(stateReason=reason,
                    parent={"id": "PARENT", "repository": repository_info(repo, private)} if parent else None,
                    subIssuesSummary={"total": 2, "completed": 1})
    else:
        base["merged"] = state == "MERGED"
    return base


def fields():
    cfg = load_config()
    return [{"id": "FIELD_" + key, "name": spec["name"], "dataType": spec["type"],
             "__typename": "ProjectV2SingleSelectField" if spec["type"] == "SINGLE_SELECT" else "ProjectV2Field",
             "options": [{"id": key + "_" + code, "name": name}
                         for code, name in spec.get("options", {}).items()]}
            for key, spec in cfg.fields.items()]


def project_event(kind="RemovedFromProjectV2Event", *, project_id="PROJECT",
                  event_id="EVENT", created_at="2026-12-27T00:00:01Z"):
    return {"__typename": kind, "id": event_id, "createdAt": created_at,
            "project": {"id": project_id} if project_id is not None else None}


class FakeGitHub:
    """Stateful synthetic GraphQL server. No network, no real Project data."""

    def __init__(self):
        self.calls = []
        self.writes = []
        self.raw_content = content()
        self.fields = fields()
        self.registered = False
        self.archived = False
        self.item_revision = "2026-12-27T00:00:00Z"
        self.values = {key: None for key in load_config().fields}
        self.project_id = "PROJECT"
        self.add_default_status = "status_todo"
        self.fail_write_number = None
        self.fail_after_write = False
        self.mutate_hook = None
        self.read_hook = None
        self.content_hook = None
        self.omit_registration = False
        self.extra_items = []
        self.field_page_size = 2
        self.value_page_size = 2
        self.history = []
        self.history_page_size = 1
        self.history_revision = "2026-12-27T00:00:01Z"
        self.history_hook = None

    def call(self, query, variables, *, mutation=False):
        operation = query.split()[1].split("(")[0]
        self.calls.append((operation, dict(variables), mutation))
        if operation == "Project":
            self.assert_fixed(variables)
            return {"user": {"login": "dj-kata",
                             "projectV2": {"id": self.project_id, "number": 2}}}
        if operation == "Fields":
            c = int(variables["cursor"] or "0")
            end = c + self.field_page_size
            return {"node": {"id": self.project_id, "fields": page(
                self.fields[c:end], next_cursor=str(end) if end < len(self.fields) else None)}}
        if operation == "Content":
            if self.content_hook:
                self.content_hook(self)
            return {"repository": {**repository_info("dj-kata/sdvx_helper"),
                                   "issueOrPullRequest": self.raw_content}}
        if operation == "ContentItems":
            rows = [{"id": x["id"], "isArchived": x["isArchived"], "project": {"id": self.project_id}}
                    for x in self.extra_items if x["content"]["id"] == self.raw_content["id"]]
            if self.registered and not self.omit_registration:
                rows.append({"id": "ITEM", "isArchived": self.archived, "project": {"id": self.project_id}})
            c = int(variables["cursor"] or "0")
            return {"node": {"__typename": self.raw_content["__typename"], "id": "C1",
                      "projectItems": page(rows[c:c+1], next_cursor=str(c+1) if c+1 < len(rows) else None)}}
        if operation == "RegistrationHistory":
            assert not mutation and variables["content"] == self.raw_content["id"]
            if self.history_hook:
                self.history_hook(self, variables)
            c = int(variables["cursor"] or "0")
            end = c + self.history_page_size
            history = page(self.history[c:end], next_cursor=str(end) if end < len(self.history) else None)
            history["updatedAt"] = self.history_revision
            typename = self.raw_content["__typename"]
            key = "issueHistory" if typename == "Issue" else "prHistory"
            return {"node": {"__typename": typename, "id": self.raw_content["id"],
                             "updatedAt": self.raw_content["updatedAt"], key: history}}
        if operation == "Items":
            rows = list(self.extra_items)
            if self.registered and not self.omit_registration:
                rows.append({"id": "ITEM", "isArchived": self.archived, "content": self.raw_content})
            c = int(variables["cursor"] or "0")
            return {"node": {"id": self.project_id, "items": page(rows[c:c+1],
                        next_cursor=str(c+1) if c+1 < len(rows) else None)}}
        if operation == "Item":
            if self.read_hook:
                self.read_hook(self, variables)
            nodes = []
            for key, value in self.values.items():
                if value is None:
                    continue
                node = {"field": {"id": "FIELD_" + key}}
                if key == "next_step":
                    node.update(__typename="ProjectV2ItemFieldTextValue", text=value)
                else:
                    node.update(__typename="ProjectV2ItemFieldSingleSelectValue", optionId=value)
                nodes.append(node)
            c = int(variables["cursor"] or "0")
            end = c + self.value_page_size
            return {"node": {"id": "ITEM", "isArchived": self.archived,
                "updatedAt": self.item_revision, "project": {"id": self.project_id},
                "content": {"__typename": self.raw_content["__typename"], "id": "C1"},
                "fieldValues": page(nodes[c:end], next_cursor=str(end) if end < len(nodes) else None)}}
        if operation == "Add":
            assert mutation and variables["input"] == {"projectId": self.project_id, "contentId": "C1"}
            self.writes.append(("add",))
            if not self.registered:
                self.registered = True
                self.values["status"] = self.add_default_status
                self.history.append(project_event("AddedToProjectV2Event",
                    project_id=self.project_id, event_id=f"ADDED{self.writes.count(('add',))}"))
            return {"addProjectV2ItemById": {"item": {"id": "ITEM"}}}
        if operation in ("Update", "Clear"):
            assert mutation
            v = variables["input"]
            assert v["projectId"] == self.project_id and v["itemId"] == "ITEM"
            key = v["fieldId"].removeprefix("FIELD_")
            value = next(iter(v["value"].values())) if operation == "Update" else None
            self.writes.append((key, value))
            fail = len(self.writes) == self.fail_write_number
            if fail and not self.fail_after_write:
                raise ProjectError("API_TEMPORARY_FAILURE")
            self.values[key] = value
            self.item_revision = f"2026-12-27T00:01:{len(self.writes):02d}Z"
            if self.mutate_hook:
                self.mutate_hook(self, key)
            if fail:
                raise ProjectError("API_TEMPORARY_FAILURE")
            key = "updateProjectV2ItemFieldValue" if operation == "Update" else "clearProjectV2ItemFieldValue"
            return {key: {"projectV2Item": {"id": "ITEM"}}}
        raise AssertionError("unexpected test operation")

    @staticmethod
    def assert_fixed(variables):
        assert variables == {"owner": "dj-kata", "number": 2}


class APIContractTest(unittest.TestCase):
    def setUp(self):
        self.fake = FakeGitHub()
        self.api = ProjectAPI(self.fake)

    def test_field_pagination_name_and_option_lookup(self):
        schema = self.api.resolve()
        self.assertEqual(schema.fields["action"].options["review"], "action_review")
        self.assertEqual([c[1]["cursor"] for c in self.fake.calls if c[0] == "Fields"],
                         [None, "2", "4"])

    def test_missing_duplicate_wrongtype_option(self):
        for modify in (
                lambda fs: fs.pop(0),
                lambda fs: fs.append(fs[0].copy()),
                lambda fs: fs[0].update(dataType="TEXT"),
                lambda fs: fs[0]["options"].pop(),
                lambda fs: fs[0]["options"].append(fs[0]["options"][0].copy())):
            with self.subTest(modify=modify):
                self.fake.fields = fields()
                modify(self.fake.fields)
                with self.assertRaises(ProjectError):
                    self.api.resolve()
        self.assertFalse(self.fake.writes)

    def test_content_actual_kind_parent_closed_reason(self):
        self.fake.raw_content = content(parent=True, state="CLOSED", reason="COMPLETED")
        c = self.api.content("dj-kata/sdvx_helper", 7, "issue")
        self.assertTrue(c.complete and c.has_parent)
        self.assertEqual(c.parent_content_id, "PARENT")
        self.assertEqual((c.subissues, c.completed_subissues), (2, 1))
        self.fake.raw_content = content(state="CLOSED", reason="NOT_PLANNED")
        self.assertFalse(self.api.content("dj-kata/sdvx_helper", 7, "issue").complete)
        self.fake.raw_content = content("pr", state="MERGED")
        self.assertTrue(self.api.content("dj-kata/sdvx_helper", 7, "pr").complete)
        with self.assertRaisesRegex(ProjectError, "CONTENT_KIND"):
            self.api.content("dj-kata/sdvx_helper", 7, "issue")
        self.fake.raw_content = content("pr", state="CLOSED")
        self.assertFalse(self.api.content("dj-kata/sdvx_helper", 7, "pr").complete)

    def test_private_or_disallowed_repository_rejected(self):
        self.fake.raw_content = content(private=True)
        with self.assertRaises(ProjectError):
            self.api.content("dj-kata/sdvx_helper", 7, "issue")
        before = len(self.fake.calls)
        with self.assertRaises(ProjectError):
            self.api.content("other/private", 7, "issue")
        self.assertEqual(len(self.fake.calls), before)

    def test_items_and_field_values_paginate_and_redact(self):
        self.fake.registered = True
        self.fake.extra_items = [{"id": "OTHER", "isArchived": False, "content": content(private=True)}]
        schema = self.api.resolve()
        items = list(self.api.items(schema))
        self.assertEqual(len(items), 2)
        self.assertIsNone(items[0].content)
        self.fake.values.update(status="status_todo", category="category_task", action="action_review",
                                target="target_now", next_step="synthetic")
        item = self.api.read_item(schema, items[1])
        self.assertEqual(item.values, self.fake.values)
        self.assertEqual([c[1]["cursor"] for c in self.fake.calls if c[0] == "Item"], [None, "2", "4"])

    def test_archived_duplicate_and_changing_page_rejected(self):
        schema = self.api.resolve()
        c = self.api.content("dj-kata/sdvx_helper", 7, "issue")
        self.fake.registered = True
        self.fake.archived = True
        with self.assertRaisesRegex(ProjectError, "ARCHIVED"):
            self.api.find(schema, c)
        self.fake.archived = False
        self.fake.extra_items = [{"id": "OTHER", "isArchived": False, "content": self.fake.raw_content}]
        with self.assertRaisesRegex(ProjectError, "DUPLICATE"):
            self.api.find(schema, c)
        self.fake.extra_items = []
        self.fake.values.update(status="status_todo", action="action_review", target="target_now")
        reg = self.api.find(schema, c)
        self.fake.read_hook = lambda f, v: setattr(f, "item_revision", "2026-12-27T00:02:00Z") if v["cursor"] else None
        with self.assertRaisesRegex(ProjectError, "ITEM_CHANGED"):
            self.api.read_item(schema, reg)

    def test_target_cannot_be_written_even_directly(self):
        self.fake.registered = True
        schema = self.api.resolve()
        item = self.api.read_item(schema, next(self.api.items(schema)))
        with self.assertRaisesRegex(ProjectError, "FIELD_NOT_WRITABLE"):
            self.api.write_field(schema, item, "target", "target_now")
        self.assertFalse(self.fake.writes)


class TransportTest(unittest.TestCase):
    def _client(self, effects, token="synthetic-unpublished-token"):
        opener = Mock()
        opener.open.side_effect = effects
        sleep = Mock()
        return GraphQLClient(token, opener=opener, sleep=sleep), opener, sleep

    @staticmethod
    def response(payload):
        return io.BytesIO(json.dumps(payload).encode())

    def test_read_retry_bounded_timeout_and_rate_limit(self):
        err = urllib.error.HTTPError("https://api.github.com/graphql", 429, "private raw message",
                                     {"Retry-After": "5"}, None)
        client, opener, sleep = self._client([socket.timeout("private"), err, self.response({"data": {"ok": 1}})])
        self.assertEqual(client.call("query X{x}", {}), {"ok": 1})
        self.assertEqual(opener.open.call_count, 3)
        self.assertEqual([a.args[0] for a in sleep.call_args_list], [1, 5])

    def test_rate_limit_long_backoff_not_retried_early(self):
        err = urllib.error.HTTPError("https://api.github.com/graphql", 429, "SECRET",
                                     {"Retry-After": "999"}, None)
        client, opener, sleep = self._client([err])
        with self.assertRaisesRegex(ProjectError, "^API_RATE_LIMIT$"):
            client.call("query X{x}", {})
        self.assertEqual(opener.open.call_count, 1)
        sleep.assert_not_called()

    def test_mutation_no_blind_retry(self):
        client, opener, sleep = self._client([socket.timeout("private token"), self.response({"data": {}})])
        with self.assertRaisesRegex(ProjectError, "^API_TEMPORARY_FAILURE$"):
            client.call("mutation X{x}", {}, mutation=True)
        self.assertEqual(opener.open.call_count, 1)
        sleep.assert_not_called()

    def test_permissions_and_graphql_partial_data_redacted(self):
        for effect, expected in (
            (urllib.error.HTTPError("https://api.github.com/graphql", 401, "SECRET", {}, None), "API_PERMISSION"),
            (self.response({"data": {"private": "SECRET"}, "errors": [{"type": "FORBIDDEN", "message": "SECRET"}]}), "API_PERMISSION"),
            (self.response({"data": {"private": "SECRET"}, "errors": [{"message": "SECRET"}]}), "API_GRAPHQL_ERROR"),
        ):
            with self.subTest(expected=expected):
                client, opener, sleep = self._client([effect])
                with self.assertRaisesRegex(ProjectError, "^" + expected + "$") as exc:
                    client.call("query X{x}", {})
                self.assertNotIn("SECRET", str(exc.exception))
                sleep.assert_not_called()

    def test_missing_token_and_invalid_response(self):
        with patch.dict("os.environ", {}, clear=True):
            with self.assertRaisesRegex(ProjectError, "TOKEN_MISSING"):
                GraphQLClient.from_env()
        client, _, _ = self._client([io.BytesIO(b"raw private content")])
        with self.assertRaisesRegex(ProjectError, "^API_RESPONSE_INVALID$"):
            client.call("query X{x}", {})


if __name__ == "__main__":
    unittest.main()
