"""Synthetic REST responses only; no credentials, network, or Project writes."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import unittest
from unittest.mock import patch

from tools.project_request_ingress import (
    API, REPOSITORY, OWNER_ID, OWNER_LOGIN, APP_ID, APP_SLUG,
    IngressConfig, IngressError, IngressClient, REQUEST_PREFIX, APPROVAL_PREFIX,
    parse_request, parse_approval, parse_recovery, RECOVERY_PREFIX,
)


NOW = datetime(2026, 12, 27, 16, tzinfo=timezone.utc)
STAMP = "2026-12-27T15:00:00Z"
APPROVED = "2026-12-27T15:30:00Z"
REPO = f"{API}/repos/{REPOSITORY}"
ISSUE = f"{REPO}/issues/123"
CONF = IngressConfig(456, 123, 789)


def request_fields(**overrides):
    data = dict(repository="dj-kata/sdvx_helper", number=61, kind="issue",
                event="review", expected_revision=STAMP, expected_status="in_progress",
                expected_action="clear", expected_next_step_code="working",
                expected_category="task", next_step_code="review",
                apply=True, register="none", reported_agent="dot")
    data.update(overrides)
    return data


def comment(ident, body, *, approval=False, **overrides):
    data = dict(id=ident, body=body, url=f"{REPO}/issues/comments/{ident}",
                issue_url=ISSUE, user=dict(id=OWNER_ID, login=OWNER_LOGIN, type="User"),
                author_association="OWNER",
                performed_via_github_app=None if approval else dict(id=APP_ID, slug=APP_SLUG),
                created_at=APPROVED if approval else STAMP,
                updated_at=APPROVED if approval else STAMP)
    data.update(overrides)
    return data


def req_comment(ident=101, **fields):
    return comment(ident, REQUEST_PREFIX + json.dumps(request_fields(**fields)))


def approval_comment(req, ident=102, **fields):
    value = dict(request_id=req["id"], digest=hashlib.sha256(req["body"].encode()).hexdigest())
    value.update(fields)
    return comment(ident, APPROVAL_PREFIX + json.dumps(value), approval=True)


class Response(io.BytesIO):
    def __init__(self, url, value, *, status=200, redirected=None):
        super().__init__(json.dumps(value).encode())
        self.url = redirected or url
        self.status = status

    def geturl(self):
        return self.url


class Rest:
    def __init__(self, comments=()):
        self.calls = []
        self.values = {REPO: dict(id=456, full_name=REPOSITORY, private=False, default_branch="main",
                                  owner=dict(id=OWNER_ID, login=OWNER_LOGIN)),
                       ISSUE: dict(id=789, number=123, repository_url=REPO,
                                   url=ISSUE, state="open")}
        self.comments(*comments)

    def comments(self, *comments):
        self.values[f"{ISSUE}/comments?per_page=100&page=1"] = list(comments)
        self.values[ISSUE]["comments"] = len(comments)
        for c in comments:
            self.values[c["url"]] = c

    def open(self, req, timeout):
        self.calls.append((req.method, req.full_url))
        assert req.method == "GET"
        return Response(req.full_url, self.values[req.full_url])

    def client(self):
        return IngressClient("synthetic-token", CONF, opener=self.open, now=lambda: NOW)


class Parsing(unittest.TestCase):
    def test_valid_request_and_approval_exact_digest(self):
        req = req_comment()
        env = parse_request(req, CONF, NOW)
        app = parse_approval(approval_comment(req), CONF, NOW)
        self.assertEqual(env.digest, app.digest)
        self.assertEqual(env.request.event, "review")
        self.assertEqual(env.reported_agent, "dot")
        self.assertTrue(env.request.apply)
        self.assertEqual(app.request_id, env.comment_id)

    def test_request_requires_real_app_and_owner_metadata(self):
        for metadata in (
            {"performed_via_github_app": None},
            {"performed_via_github_app": {"id": APP_ID, "slug": "fake"}},
            {"performed_via_github_app": {"id": 1, "slug": APP_SLUG}},
            {"user": {"id": 1, "login": OWNER_LOGIN, "type": "User"}},
            {"user": {"id": OWNER_ID, "login": OWNER_LOGIN, "type": "Bot"}},
            {"author_association": "MEMBER"},
            {"issue_url": f"{REPO}/issues/999"},
            {"url": f"{REPO}/pulls/comments/101"},
        ):
            with self.subTest(metadata=metadata), self.assertRaises(IngressError):
                parse_request(dict(req_comment(), **metadata), CONF, NOW)
        raw = req_comment()
        del raw["performed_via_github_app"]
        with self.assertRaises(IngressError):
            parse_request(raw, CONF, NOW)

    def test_app_cannot_approve_and_missing_null_not_accepted(self):
        req = req_comment()
        app = approval_comment(req)
        app["performed_via_github_app"] = req["performed_via_github_app"]
        with self.assertRaises(IngressError):
            parse_approval(app, CONF, NOW)
        del app["performed_via_github_app"]
        with self.assertRaises(IngressError):
            parse_approval(app, CONF, NOW)

    def test_malformed_unknown_and_private_values_rejected(self):
        variants = (
            {"number": True}, {"number": -1}, {"number": 2**31},
            {"repository": "dj-kata/private"}, {"repository": "https://evil"},
            {"apply": "true"}, {"event": "setup"}, {"kind": "other"},
            {"register": "theme"}, {"reported_agent": "secret"},
            {"target": "now"}, {"retry_partial": True}, {"expected_item_revision": STAMP},
            {"expected_category": "秘密"}, {"expected_action": ""},
            {"expected_status": "秘密"}, {"expected_next_step_code": "秘密"},
            {"next_step_code": "working"}, {"next_step_code": None},
            {"resolved_action": "review"}, {"resolved_action": None},
            {"expected_revision": "bad"}, {"expected_revision": APPROVED},
        )
        for fields in variants:
            with self.subTest(fields=fields), self.assertRaises(IngressError):
                parse_request(req_comment(**fields), CONF, NOW)
        for field in request_fields():
            if field in ("reported_agent", "register"):
                continue
            data = request_fields()
            del data[field]
            with self.subTest(missing=field), self.assertRaises(IngressError):
                parse_request(comment(101, REQUEST_PREFIX + json.dumps(data)), CONF, NOW)

    def test_duplicate_keys_exact_utf8_size_and_approval_schema(self):
        raw = req_comment()
        for body in (raw["body"][:-1] + ', "number":61}',
                     raw["body"].replace('"number": 61', '"number": NaN'),
                     "prefix" + raw["body"], raw["body"] + "\ud800",
                     raw["body"] + " " * 4096):
            with self.subTest(), self.assertRaises(IngressError):
                parse_request(dict(raw, body=body), CONF, NOW)
        for fields in ({"request_id": True}, {"digest": "a" * 63},
                       {"digest": "A" * 64}, {"other": 1}):
            with self.subTest(fields=fields), self.assertRaises(IngressError):
                parse_approval(approval_comment(raw, **fields), CONF, NOW)

    def test_edit_ttl_future_rejected(self):
        raw = req_comment()
        for meta in ({"updated_at": APPROVED},
                     {"created_at": "2026-12-26T16:00:00Z", "updated_at": "2026-12-26T16:00:00Z"},
                     {"created_at": "2026-12-27T17:00:00Z", "updated_at": "2026-12-27T17:00:00Z"}):
            with self.subTest(meta=meta), self.assertRaises(IngressError):
                parse_request(dict(raw, **meta), CONF, NOW)

    def test_explicit_resolved_action_required_for_replacement_and_completion(self):
        for event in ("verification", "complete"):
            payload = dict(event=event, next_step_code=event if event != "complete" else "clear",
                           expected_action="review")
            with self.subTest(event=event), self.assertRaises(IngressError):
                parse_request(req_comment(**payload), CONF, NOW)
            env = parse_request(req_comment(**payload, resolved_action="review"), CONF, NOW)
            self.assertEqual(env.request.resolved_action, "review")
        with self.assertRaises(IngressError):
            parse_request(req_comment(event="resume", next_step_code="resume", expected_action="review"), CONF, NOW)


class RESTTests(unittest.TestCase):
    def test_reads_only_full_pagination_and_revalidation(self):
        req = req_comment()
        app = approval_comment(req)
        rest = Rest()
        # Ordinary untrusted comments count toward pagination, not authorization.
        rest.values[f"{ISSUE}/comments?per_page=100&page=1"] = [
            {"id": i, "body": "other"} for i in range(1000, 1099)] + [req]
        rest.values[f"{ISSUE}/comments?per_page=100&page=2"] = [app]
        rest.values[ISSUE]["comments"] = 101
        rest.values[req["url"]] = req
        rest.values[app["url"]] = app
        client = rest.client()
        (env, approval), = client.approved_requests()
        self.assertEqual(client.valid_requests(), (env,))
        self.assertEqual(client.revalidate(env, approval), env.request)
        self.assertEqual(client.revalidate_request(env), env.request)
        self.assertTrue(all(method == "GET" for method, _ in rest.calls))

    def test_fixed_issue_repo_id_and_no_pr(self):
        changes = ((REPO, "id", 999), (REPO, "private", True),
                   (REPO, "full_name", "wrong"), (ISSUE, "number", 124),
                   (ISSUE, "id", 999), (ISSUE, "state", "closed"),
                   (ISSUE, "pull_request", {}))
        for url, field, value in changes:
            with self.subTest(), self.assertRaises(IngressError):
                rest = Rest()
                rest.values[url][field] = value
                rest.client().approved_requests()

    def test_standing_candidate_cannot_bypass_conflicting_owner_approval(self):
        req = req_comment()
        for approvals in (
            [approval_comment(req, digest="a" * 64)],
            [approval_comment(req), approval_comment(req, ident=103)],
            [approval_comment(req, digest="a" * 64), approval_comment(req, ident=103)],
        ):
            with self.subTest():
                client = Rest([req] + approvals).client()
                self.assertEqual(client.approved_requests(), ())
                self.assertEqual(client.valid_requests(), ())
        client = Rest([req]).client()
        self.assertEqual(client.approved_requests(), ())
        self.assertEqual(len(client.valid_requests()), 1)
        with self.assertRaises(IngressError):
            client.approved_requests(policy=True)

    def test_third_party_cannot_approve_or_block_valid_owner_approval(self):
        req = req_comment()
        fake = approval_comment(req, ident=103)
        fake["user"]["id"] = 999
        rest = Rest([req, fake])
        self.assertEqual(rest.client().approved_requests(), ())
        rest.comments(req, fake, approval_comment(req))
        self.assertEqual(len(rest.client().approved_requests()), 1)

    def test_edits_deletion_revocation_and_fresh_direct_fetch(self):
        req = req_comment()
        app = approval_comment(req)
        for mutate in ("edit-request", "edit-approval", "delete-approval", "add-conflict", "wrong-id"):
            rest = Rest([deepcopy(req), deepcopy(app)])
            client = rest.client()
            (env, approval), = client.approved_requests()
            if mutate == "edit-request":
                rest.values[req["url"]] = dict(req, body=req["body"] + " ")
            elif mutate == "edit-approval":
                rest.values[app["url"]] = dict(app, updated_at="2026-12-27T15:45:00Z")
            elif mutate == "delete-approval":
                del rest.values[app["url"]]
            elif mutate == "add-conflict":
                rest.comments(req, app, approval_comment(req, ident=103))
            else:
                rest.values[req["url"]] = dict(req, id=999)
            with self.subTest(mutate=mutate), self.assertRaises(IngressError):
                client.revalidate(env, approval)

    def test_expiry_between_listing_and_revalidation(self):
        req = req_comment()
        app = approval_comment(req)
        rest = Rest([req, app])
        times = iter([NOW, NOW + timedelta(days=1)])
        client = IngressClient("synthetic", CONF, opener=rest.open, now=lambda: next(times))
        (env, approval), = client.approved_requests()
        with self.assertRaises(IngressError):
            client.revalidate(env, approval)

    def test_no_redirect_or_raw_error_content(self):
        def redirected(req, timeout):
            return Response(req.full_url, {}, redirected="https://evil.example")
        with self.assertRaisesRegex(IngressError, "^INGRESS_HTTP_INVALID$"):
            IngressClient("synthetic", CONF, opener=redirected).get_issue()
        def rejected(req, timeout):
            raise RuntimeError("secret simulated payload")
        with self.assertRaisesRegex(IngressError, "^INGRESS_REST_READ_FAILED$"):
            IngressClient("synthetic", CONF, opener=rejected).get_issue()

    def test_owner_recovery_only_abandon_independent_of_original(self):
        req = req_comment()
        recovery = comment(800, RECOVERY_PREFIX + json.dumps({
            "request_id": req["id"], "digest": hashlib.sha256(req["body"].encode()).hexdigest(),
            "decision": "abandon"}), approval=True)
        # The original has been removed, but no new apply can be authorized.
        rest = Rest([recovery])
        client = rest.client()
        (abandon,), = (client.recovery_requests(),)
        self.assertEqual(client.revalidate_recovery(abandon), abandon)
        self.assertEqual(client.approved_requests(), ())
        self.assertEqual(client.valid_requests(), ())
        fake = dict(recovery, performed_via_github_app=req["performed_via_github_app"])
        with self.assertRaises(IngressError):
            parse_recovery(fake, CONF, NOW)
        with self.assertRaises(IngressError):
            parse_recovery(dict(recovery, body=recovery["body"].replace("abandon", "retry")), CONF, NOW)
        rest.values[recovery["url"]] = dict(recovery, updated_at="2026-12-27T15:45:00Z")
        with self.assertRaises(IngressError):
            client.revalidate_recovery(abandon)

    def test_multiple_authentic_recovery_comments_fail_closed(self):
        body = RECOVERY_PREFIX + json.dumps({
            "request_id": 1234, "digest": "c" * 64, "decision": "abandon"})
        client = Rest([comment(500, body, approval=True),
                       comment(501, body, approval=True)]).client()
        self.assertEqual(client.recovery_requests(), ())

    def test_repeated_pages_or_limit_fail_closed(self):
        rest = Rest()
        values = [{"id": i + 1000} for i in range(100)]
        rest.values[f"{ISSUE}/comments?per_page=100&page=1"] = values
        rest.values[f"{ISSUE}/comments?per_page=100&page=2"] = values
        rest.values[ISSUE]["comments"] = 200
        with self.assertRaisesRegex(IngressError, "INGRESS_PAGINATION_UNSTABLE"):
            rest.client().list_comments()
        with patch("tools.project_request_ingress.MAX_PAGES", 1):
            with self.assertRaisesRegex(IngressError, "INGRESS_COMMENT_COUNT_INVALID"):
                rest.client().list_comments()

    def test_official_count_and_identity_verify_at_both_ends(self):
        req = req_comment()
        app = approval_comment(req)
        for scenario in ("missing-page", "added", "deleted", "wrong-issue"):
            rest = Rest([req, app])
            if scenario == "missing-page":
                rest.values[ISSUE]["comments"] = 3
            calls = 0
            def open_with_race(request, timeout):
                nonlocal calls
                if request.full_url == ISSUE:
                    calls += 1
                    if calls == 2:
                        if scenario == "added":
                            rest.values[ISSUE]["comments"] += 1
                        elif scenario == "deleted":
                            rest.values[ISSUE]["comments"] -= 1
                        elif scenario == "wrong-issue":
                            rest.values[ISSUE]["id"] = 9999
                return rest.open(request, timeout)
            with self.subTest(scenario=scenario), self.assertRaises(IngressError):
                IngressClient("synthetic", CONF, opener=open_with_race,
                              now=lambda: NOW).approved_requests()


if __name__ == "__main__":
    unittest.main()


class AdditionalGuardTests(unittest.TestCase):
    def test_authorization_mode_does_not_fall_back_to_pilot_approval(self):
        standing = req_comment(authorization="standing")
        rest = Rest([standing, approval_comment(standing)])
        self.assertEqual(rest.client().approved_requests(), ())
        self.assertEqual(rest.client().valid_requests()[0].authorization, "standing")
        with self.assertRaises(IngressError):
            parse_request(req_comment(authorization="automatic"), CONF, NOW)

    def test_current_main_head_required(self):
        rest = Rest()
        url = f"{REPO}/git/ref/heads/main"
        sha = "a"*40
        rest.values[url] = {"ref": "refs/heads/main", "url": f"{REPO}/git/refs/heads/main",
                            "object": {"type": "commit", "sha": sha}}
        self.assertEqual(rest.client().check_main_head(sha), sha)
        for value in ("b"*40, "main", "a"*39):
            with self.assertRaises(IngressError):
                rest.client().check_main_head(value)
        rest.values[url]["object"]["type"] = "tag"
        with self.assertRaises(IngressError):
            rest.client().check_main_head(sha)

    def test_recovery_requires_completed_matching_run_before_owner_approval(self):
        rest = Rest()
        url = f"{REPO}/actions/runs/42"
        details = dict(id=42, path=".github/workflows/project-requests.yml",
                       head_branch="main", run_attempt=1,
                       repository=dict(id=456, full_name=REPOSITORY),
                       status="completed", conclusion="cancelled",
                       updated_at="2026-12-27T15:00:00Z")
        rest.values[url] = details
        self.assertTrue(rest.client().completed_run_before(42, NOW))
        for change in (
            {"status": "in_progress"}, {"path": ".github/workflows/other.yml"},
            {"head_branch": "feature"}, {"run_attempt": 2}, {"id": 43},
            {"updated_at": "2026-12-27T16:00:00Z"}, {"conclusion": None},
        ):
            with self.subTest(change=change), self.assertRaises(IngressError):
                rest.values[url] = details | change
                rest.client().completed_run_before(42, NOW)
