"""P13 A1a synthetic fixtures: no live GitHub or credentials."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from http.client import HTTPException, IncompleteRead, BadStatusLine, RemoteDisconnected
import io
import json
import os
from pathlib import Path
import subprocess
import shutil
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import urllib.error

from tools import project_standing_plan as p
from tools.project_request_worker import StandingPolicy

NOW = datetime(2026, 12, 29, 1, 2, 3, tzinfo=timezone.utc)
START = NOW - timedelta(hours=1)
END = NOW + timedelta(days=1)
REPO = "dj-kata/dev-workflow"
OTHER = "dj-kata/sdvx_helper"
A = REPO, 1, "issue"
B = REPO, 2, "pr"
C = OTHER, 1, "issue"
WD = Path(__file__).resolve().parents[1]


def raw(items=(A,), *, events=("working",), start=START, end=END):
    return json.dumps({"version": 1, "not_before": p.stamp(start), "expires_at": p.stamp(end),
                       "items": [{"repository": k[0], "number": k[1], "kind": k[2], "events": list(events)}
                                 for k in items]}, separators=(",", ":"))


def identity(key):
    return (p.REPOSITORY_IDS[key[0]], key[1] + (10000 if key[2] == "pr" else 0))


class FakeAPI:
    def __init__(self):
        self.calls = []
        self.overrides = {}

    def observe(self, keys):
        keys = list(keys)
        self.calls.append(keys)
        return {k: self.overrides.get(k, p.Observation(k, identity(k), "題名", "Open", NOW)) for k in keys}


class Response(io.BytesIO):
    status = 200

    def __init__(self, url, obj):
        super().__init__(json.dumps(obj).encode())
        self.url = url

    def geturl(self):
        return self.url


class Opener:
    def __init__(self):
        self.calls = []
        self.overrides = {}

    def open(self, req, timeout):
        self.calls.append((req, timeout))
        path = req.full_url.removeprefix("https://api.github.com/repos/")
        parts = path.split("/")
        repo = "/".join(parts[:2])
        rid = identity((repo, 1, "issue"))[0]
        if path in self.overrides:
            value = self.overrides[path]
            if isinstance(value, Exception):
                raise value
        elif len(parts) == 2:
            value = {"full_name": repo, "id": rid, "owner": {"login": "dj-kata"}, "html_url": f"https://github.com/{repo}",
                     "private": False, "visibility": "public"}
        else:
            num = int(parts[-1])
            kind = "pr" if parts[-2] == "pulls" else "issue"
            key = repo, num, kind
            value = {"url": req.full_url, "html_url": p.key_url(key), "number": num,
                     "id": identity(key)[1], "state": "open", "title": "title", "updated_at": p.stamp(NOW)}
            if kind == "pr":
                value.update(base={"repo": {"full_name": repo, "id": rid, "private": False}},
                             merged=False, merged_at=None)
            else:
                value["repository_url"] = f"https://api.github.com/repos/{repo}"
        return Response(req.full_url, value)


class MemoryStore:
    def __init__(self, state=p.State()):
        self.state = state
        self.writes = []

    def load(self):
        return self.state

    def save(self, s):
        self.writes.append(s)
        self.state = s


class PolicyTest(unittest.TestCase):
    def test_worker_roundtrip(self):
        policy = p.policy_parse(raw((A, B, C), events=p.REQUEST_EVENTS))
        self.assertEqual(StandingPolicy.parse(p.compact(p.policy_dict(policy))), policy)

    def test_strict_schema_variants(self):
        good = json.loads(raw())
        for change in (
            {"version": True}, {"version": 2}, {"version": 1.0},
            {"extra": True}, {"items": []}, {"items": [None]},
            {"items": [{"repository": REPO, "number": True, "kind": "issue", "events": ["working"]}]},
            {"items": [{"repository": REPO, "number": 2**31, "kind": "issue", "events": ["working"]}]},
            {"items": [{"repository": "x/y", "number": 1, "kind": "issue", "events": ["working"]}]},
            {"items": [{"repository": REPO, "number": 1, "kind": "issue", "events": ["setup"]}]},
            {"items": [{"repository": REPO, "number": 1, "kind": "issue", "events": ["working", "working"]}]},
            {"items": [{"repository": REPO, "number": 1, "kind": "issue", "events": []}]},
            {"items": good["items"]*2},
            {"not_before": "2026-12-29 01:00"},
            {"expires_at": p.stamp(START)},
            {"expires_at": p.stamp(START+timedelta(days=30, microseconds=1))},
        ):
            with self.subTest(change=change):
                with self.assertRaises(p.PlanError):
                    p.policy_parse(json.dumps({**good, **change}))

    def test_duplicate_keys_and_nonfinite(self):
        for text in (raw().replace('"version":1', '"version":1,"version":1'), raw().replace('"version":1', '"version":NaN')):
            with self.assertRaises(p.PlanError):
                p.policy_parse(text)

    def test_byte_boundary(self):
        s = raw()
        p.policy_parse(s + " "*(p.MAX_POLICY_BYTES-len(s.encode())))
        with self.assertRaises(p.PlanError):
            p.policy_parse(s + " "*(p.MAX_POLICY_BYTES-len(s.encode())+1))

    def test_item_boundary(self):
        for n in (1, 100):
            self.assertEqual(len(p.policy_parse(raw(tuple((REPO, i+1, "issue") for i in range(n)))).items), n)
        for n in (0, 101):
            with self.assertRaises(p.PlanError):
                p.policy_parse(raw(tuple((REPO, i+1, "issue") for i in range(n))))

    def test_thirty_days_exact(self):
        p.policy_parse(raw(end=START+timedelta(days=30)))

    def test_local_empty_only(self):
        proposal = p.Proposal(p.StandingPolicy(START, END, ()))
        self.assertEqual(p.validate(proposal), proposal)
        with self.assertRaises(p.PlanError):
            p.policy_parse(p.compact(p.policy_dict(proposal.policy)))

    def test_same_repo_number_kind_conflict(self):
        policy = p.policy_parse(raw((A, (REPO, 1, "pr"))))
        with self.assertRaises(p.PlanError):
            p.validate(p.Proposal(policy))

    def test_urls_exact(self):
        for k in (A, B, C):
            self.assertEqual(p.parse_url(p.key_url(k)), k)
        for s in (
            p.key_url(A)+"/", p.key_url(A)+"?x=1", p.key_url(A)+"#comment",
            p.key_url(A).replace("https", "http"), p.key_url(A).replace("github.com", "github.com:443"),
            p.key_url(A).replace("github.com", "evil@github.com"), p.key_url(A).replace("issues/1", "issues/01"),
            p.key_url(A).replace("issues/1", "issues/%31"), p.key_url(A).replace(REPO, "other/repo"),
            p.key_url(A).replace(REPO, REPO.upper()), p.key_url(A).replace("issues/1", "issues/0"),
            p.key_url(A).replace("issues/1", "issues/2147483648"), p.key_url(A)+"\n",
        ):
            with self.subTest(s=s), self.assertRaises(p.PlanError):
                p.parse_url(s)


class ApiTest(unittest.TestCase):
    def test_public_get_and_dedupe(self):
        fake = Opener()
        api = p.PublicMetadata(opener=fake)
        results = api.observe([A, B, A, C])
        self.assertEqual([results[k].identity for k in (A, B, C)], [identity(k) for k in (A, B, C)])
        self.assertEqual(api.calls, 5)
        for req, timeout in fake.calls:
            self.assertEqual(req.get_method(), "GET")
            self.assertTrue(req.full_url.startswith("https://api.github.com/repos/"))
            self.assertIsNone(req.data)
            self.assertFalse(any(k.lower() in ("authorization", "cookie", "proxy-authorization") for k, _ in req.header_items()))
            self.assertGreater(timeout, 0)
            self.assertLessEqual(timeout, p.API_TIMEOUT)

    def test_nondiscovery(self):
        fake = Opener()
        # Poison common credential values: request headers still contain none.
        with patch.dict(os.environ, {"GH_TOKEN":"synthetic", "GITHUB_TOKEN":"synthetic",
                                    "PROJECT_TOKEN":"synthetic", "HTTPS_PROXY":"http://synthetic.invalid"}):
            api = p.PublicMetadata(opener=fake)
            self.assertIsNotNone(api.observe([A])[A].identity)
        self.assertFalse(any("synthetic" in str(r.header_items()) for r, _ in fake.calls))
        # Actual construction has no handlers for auth, no arbitrary proxy.
        live = p.PublicMetadata()
        self.assertFalse(any(isinstance(h, (p.urllib.request.HTTPBasicAuthHandler,
            p.urllib.request.HTTPDigestAuthHandler, p.urllib.request.ProxyBasicAuthHandler)) for h in live.opener.handlers))

    def test_repository_private_renamed_and_deleted(self):
        for change in ({"private": True}, {"visibility": "private"}, {"full_name": "other/repo"}, {"id": True}):
            fake = Opener()
            fake.overrides[REPO] = {"full_name": REPO, "id": p.REPOSITORY_IDS[REPO], "html_url": f"https://github.com/{REPO}",
                                     "private": False, "visibility": "public", "owner": {"login":"dj-kata"}, **change}
            result = p.PublicMetadata(opener=fake).observe([A, B])
            self.assertTrue(all(r.identity is None for r in result.values()))
            self.assertEqual(len(fake.calls), 1)

    def test_redirect_and_failure(self):
        for code, expected in ((301, "PUBLIC_REDIRECT"), (404, "PUBLIC_UNAVAILABLE"), (403, "PUBLIC_UNAVAILABLE"), (429, "PUBLIC_RATE_LIMIT")):
            fake = Opener()
            fake.overrides[REPO] = urllib.error.HTTPError("ignored", code, "not printed", {}, io.BytesIO())
            results = p.PublicMetadata(opener=fake).observe([A, B])
            self.assertEqual(results[A].code, expected)
            self.assertEqual(results[B].code, expected)
            self.assertEqual(len(fake.calls), 1)
        self.assertIsNone(p.NoRedirect().redirect_request(None, None, 301, "", {}, "https://evil.invalid"))

    def test_response_transfer_number_kind_title(self):
        url = f"https://api.github.com/repos/{REPO}/issues/1"
        base = {"url": url, "html_url": p.key_url(A), "number": 1, "id": 1, "state": "open",
                "title": "\x1b[2J\u202e\nX", "updated_at": p.stamp(NOW),
                "repository_url": f"https://api.github.com/repos/{REPO}"}
        for change in ({"html_url": p.key_url(C)}, {"number": 2}, {"pull_request": {}},
                       {"repository_url": "https://api.github.com/repos/other/repo"}, {"updated_at": "bad"}):
            fake = Opener()
            fake.overrides[REPO+"/issues/1"] = {**base, **change}
            self.assertIsNone(p.PublicMetadata(opener=fake).observe([A])[A].identity)
        fake = Opener()
        fake.overrides[REPO+"/issues/1"] = base
        obs = p.PublicMetadata(opener=fake).observe([A])[A]
        self.assertTrue(obs.identity)
        self.assertNotIn("\x1b", obs.title)
        self.assertNotIn("\u202e", obs.title)
        self.assertNotIn("\n", obs.title)

    def test_cleanup_completed_distinction(self):
        url = f"https://api.github.com/repos/{REPO}/issues/1"
        base = {"url": url, "html_url": p.key_url(A), "number": 1, "id": 1, "state": "closed",
                "title": "safe", "updated_at": p.stamp(NOW),
                "repository_url": f"https://api.github.com/repos/{REPO}"}
        for state_reason, completed in (("completed", True), ("not_planned", False), (None, False)):
            fake = Opener()
            fake.overrides[REPO+"/issues/1"] = {**base, "state_reason":state_reason}
            self.assertEqual(p.PublicMetadata(opener=fake).observe([A])[A].completed, completed)
        url = f"https://api.github.com/repos/{REPO}/pulls/2"
        base = {"url": url, "html_url": p.key_url(B), "number": 2, "id": 10002, "state": "closed",
                "title": "safe", "updated_at": p.stamp(NOW), "base": {"repo": {"full_name": REPO, "id": p.REPOSITORY_IDS[REPO], "private": False}}}
        for merged in (True, False):
            fake = Opener()
            fake.overrides[REPO+"/pulls/2"] = {**base, "merged": merged, "merged_at": p.stamp(NOW) if merged else None}
            self.assertEqual(p.PublicMetadata(opener=fake).observe([B])[B].completed, merged)

    def test_rate_limit_stop_and_budget(self):
        fake = Opener()
        fake.overrides[REPO+"/issues/1"] = urllib.error.HTTPError("unused", 403, "limit", {"X-RateLimit-Remaining":"0"}, io.BytesIO())
        results = p.PublicMetadata(opener=fake).observe([A, B, C])
        self.assertEqual(len(fake.calls), 2)
        self.assertTrue(all(r.code == "PUBLIC_RATE_LIMIT" for r in results.values()))
        fake = Opener()
        times = iter([0, 121, 122, 123])
        results = p.PublicMetadata(opener=fake, monotonic=lambda: next(times)).observe([A, B, C])
        self.assertEqual(len(fake.calls), 0)
        self.assertTrue(all(r.code == "PUBLIC_BUDGET" for r in results.values()))

    def test_no_arbitrary_path(self):
        fake = Opener()
        api = p.PublicMetadata(opener=fake)
        for path in ("/user", f"/repos/{REPO}/actions/secrets", "/repos/x/y", f"/repos/{REPO}/issues/1?x=1"):
            with self.assertRaises(p.PlanError):
                api.get(path)
        self.assertEqual(fake.calls, [])

    def test_cost_10_and_100(self):
        for n in (10, 100):
            fake = Opener()
            api = p.PublicMetadata(opener=fake)
            keys = [(REPO if i%2 else OTHER, i+1, "issue") for i in range(n)]
            started = time.perf_counter()
            values = api.observe(keys)
            elapsed = time.perf_counter()-started
            self.assertEqual(len(values), n)
            self.assertTrue(all(x.identity for x in values.values()))
            self.assertEqual(api.calls, n+2)
            self.assertGreaterEqual(elapsed, 0)


class PlannerTest(unittest.TestCase):
    def setUp(self):
        self.api = FakeAPI()
        self.planner = p.Planner(p.State(), self.api, now=lambda: NOW)

    def imported(self, owner=False, keys=(A,)):
        self.planner.import_policy(raw(keys), owner_applied=owner)
        return self.planner

    def test_import_owner_history_distinct(self):
        plan = self.imported(owner=True)
        first = plan.state.last_applied
        self.assertEqual(first.source, "owner_reported_applied")
        plan.import_policy(raw((B,)), owner_applied=False)
        self.assertEqual(plan.state.last_applied, first)
        self.assertEqual(plan.state.known.source, "known_import")
        self.assertEqual(plan.proposal.items(), {B:frozenset(("working",))})
        self.assertEqual(p.State.parse(p.compact(plan.staged().payload())), plan.staged())

    def test_batch_dedupe_preserves_events(self):
        plan = self.imported()
        counts = plan.add([A, B, C, B], ("working", "review"))
        self.assertEqual(counts, (2, 2))
        self.assertEqual(plan.proposal.items()[A], frozenset(("working",)))
        self.assertEqual(plan.proposal.items()[B], frozenset(("working", "review")))
        self.assertEqual(plan.proposal.items()[C], frozenset(("working", "review")))
        self.assertEqual(plan.proposal.policy.expires_at, END)
        self.assertGreater(plan.proposal.policy.not_before, NOW)
        self.assertEqual(self.api.calls[-1], [B, C])

    def test_conflicting_and_failed_batch_atomic(self):
        plan = self.imported()
        old = plan.proposal
        with self.assertRaises(p.PlanError):
            plan.add([(REPO, 1, "pr"), C], ("working",))
        self.assertEqual(plan.proposal, old)
        self.api.overrides[C] = p.Observation(C, None, code="PUBLIC_UNAVAILABLE")
        with self.assertRaises(p.PlanError):
            plan.add([B, C], ("working",))
        self.assertEqual(plan.proposal, old)

    def test_change_event_removal_and_cancel(self):
        plan = self.imported(keys=(A, B, C))
        saved = plan.staged()
        plan.select_events([A, B], ("review",))
        plan.remove([C])
        self.assertEqual(plan.proposal.items(), {A:frozenset(("review",)), B:frozenset(("review",))})
        self.assertNotIn(C, plan.proposal.ids())
        plan.discard(saved)
        self.assertEqual(set(plan.proposal.items()), {A, B, C})

    def test_explicit_expiry_no_implicit_extension(self):
        plan = self.imported()
        plan.add([B], ("working",))
        self.assertEqual(plan.proposal.policy.expires_at, END)
        new_end = NOW + timedelta(days=7)
        plan.expiry(new_end)
        diff = "\n".join(p.diff_lines(plan.state.known.proposal, plan.proposal))
        self.assertIn("全対象の期限延長", diff)
        self.assertIn(p.key_url(A), diff)
        self.assertIn(p.key_url(B), diff)
        self.assertEqual(plan.proposal.policy.expires_at, new_end)

    def test_expired_policy_requires_future_boundary(self):
        plan = self.planner
        plan.import_policy(raw(end=NOW-timedelta(seconds=1)))
        before = plan.proposal
        self.assertIn("期限切れ", p.warning(before.policy, NOW))
        with self.assertRaises(p.PlanError):
            plan.add([B], ("working",))
        self.assertEqual(plan.proposal, before)
        plan.expiry(END)
        self.assertGreater(plan.proposal.policy.not_before, NOW)
        self.assertEqual(plan.proposal.policy.expires_at, END)

    def test_remove_all_expired_is_local_only(self):
        plan = self.planner
        plan.import_policy(raw(end=NOW-timedelta(seconds=1)))
        plan.remove([A])
        self.assertEqual(plan.proposal.items(), {})
        plan.validate_saving()
        self.assertIn("0件", "\n".join(p.diff_lines(plan.state.known.proposal, plan.proposal)))

    def test_create_empty_then_add(self):
        plan = self.planner
        plan.new(END)
        self.assertEqual(plan.proposal.items(), {})
        plan.add([A], ("working",))
        self.assertEqual(plan.proposal.ids()[A], identity(A))
        plan.validate_saving()

    def test_unknown_and_changed_identity_never_silently_bound(self):
        plan = self.imported(keys=(A, B))
        self.api.overrides[A] = p.Observation(A, (p.REPOSITORY_IDS[REPO], 1999), "replacement", "Open", NOW)
        plan.expiry(NOW+timedelta(days=2))
        with self.assertRaises(p.PlanError):
            plan.validate_saving()
        self.assertEqual(plan.proposal.ids()[A], identity(A))
        plan.remove([A])
        with self.assertRaises(p.PlanError):
            plan.add([A], ("working",))
        plan.import_policy(raw((A, B)))
        self.assertEqual(plan.proposal.ids()[A], identity(A))
        self.assertIn("identity変更", p.obs_code(plan.proposal, plan.observations[A], A))

    def test_draft_remove_readd_and_repo_recreation(self):
        plan = self.planner
        plan.new(END)
        plan.add([A], ("working",))
        plan.remove([A])
        self.api.overrides[A] = p.Observation(A, (p.REPOSITORY_IDS[REPO], 999), "replacement", "Open", NOW)
        self.api.overrides[B] = p.Observation(B, (777, 10002), "repo replacement", "Open", NOW)
        for key in (A, B):
            with self.assertRaisesRegex(p.PlanError, "PUBLIC_IDENTITY"):
                plan.add([key], ("working",))
        self.assertFalse(plan.proposal.items())

    def test_state_reload_rejects_inconsistent_identity_across_records(self):
        plan = self.imported(True)
        updated = replace(plan.proposal, identities=((A, (777, 1)),))
        data = replace(plan.staged(), draft=updated)
        with self.assertRaisesRegex(p.PlanError, "STATE_CORRUPT"):
            p.State.parse(p.compact(data.payload()))

    def test_unknown_import_can_be_preserved_but_not_changed_saved(self):
        self.api.overrides[A] = p.Observation(A, None, code="PUBLIC_UNAVAILABLE")
        plan = self.imported()
        self.assertNotIn(A, plan.proposal.ids())
        plan.expiry(NOW+timedelta(days=2))
        self.api.overrides.pop(A)
        with self.assertRaises(p.PlanError):
            plan.validate_saving()
        self.assertNotIn(A, plan.proposal.ids())

    def test_limit_and_duplicate_content_id(self):
        plan = self.imported(keys=tuple((REPO, i+1, "issue") for i in range(100)))
        with self.assertRaises(p.PlanError):
            plan.add([C], ("working",))
        self.assertEqual(len(plan.proposal.items()), 100)
        plan = p.Planner(p.State(), self.api, now=lambda: NOW)
        plan.new(END)
        self.api.overrides[B] = p.Observation(B, identity(A), "dup", "Open", NOW)
        with self.assertRaises(p.PlanError):
            plan.add([A, B], ("working",))
        self.assertEqual(len(plan.proposal.items()), 0)

    def test_boundary_expires_during_review(self):
        t = [NOW]
        plan = p.Planner(p.State(), self.api, now=lambda: t[0])
        plan.new(END)
        plan.add([A], ("working",))
        t[0] = plan.proposal.policy.not_before
        with self.assertRaises(p.PlanError):
            plan.validate_saving()
        plan.expiry(END)  # explicit rebase, not automatic renewal
        self.assertGreater(plan.proposal.policy.not_before, t[0])
        plan.validate_saving()

    def test_warnings_utc_jst(self):
        self.assertIn("10:02:03", p.dual(NOW))
        for days, label in ((1,"期限1日以内"),(3,"期限3日以内"),(7,"期限7日以内"),(8,"期限余裕あり")):
            self.assertIn(label, p.warning(p.StandingPolicy(START,NOW+timedelta(days=days),()), NOW))


class MenuTest(unittest.TestCase):
    def invoke(self, values, store=None, api=None):
        store = store or MemoryStore()
        api = api or FakeAPI()
        messages = []
        values = iter(values)
        menu = p.Menu(store, api, read=lambda _: next(values), write=messages.append, now=lambda: NOW)
        code = menu.run()
        return code, "\n".join(messages), store, api

    def test_menu_batch_save(self):
        code, msg, store, api = self.invoke([
            "10", p.stamp(END), "SET", "2", p.key_url(A), p.key_url(C), p.key_url(A), "", "1",
            "7", "8", "SAVE", "0"])
        self.assertEqual(code, 0)
        self.assertEqual(len(store.writes), 1)
        self.assertEqual(set(store.state.draft.items()), {A, C})
        self.assertIn("重複維持 1件", msg)
        self.assertIn("remote未確認・未変更", msg)

    def test_menu_cancel_and_no_implicit_event_expansion(self):
        code, msg, store, api = self.invoke(["10", p.stamp(END), "SET", "2", p.key_url(A), "", "", "11", "DISCARD", "0"])
        self.assertEqual(code, 0)
        self.assertFalse(store.writes)
        self.assertFalse(api.calls)

    def test_menu_import_applied_vs_remote(self):
        code, msg, store, api = self.invoke(["9", raw(), "", "APPLIED", "8", "SAVE", "1", "0"])
        self.assertEqual(code, 0)
        self.assertEqual(store.state.known.source, "owner_reported_applied")
        self.assertIn("本人申告のみ", msg)
        self.assertIn("remote未確認・未変更", msg)

    def test_extension_requires_confirmation(self):
        plan = p.Planner(p.State(), FakeAPI(), now=lambda: NOW)
        plan.import_policy(raw())
        store = MemoryStore(plan.staged())
        _, msg, store, _ = self.invoke(["5", p.stamp(NOW+timedelta(days=2)), "SET", "8", "cancel", "0", "DISCARD"], store)
        self.assertEqual(store.writes, [])
        self.assertIn("期限延長", msg)

    def test_cleanup_does_not_delete(self):
        plan = p.Planner(p.State(), FakeAPI(), now=lambda: NOW)
        plan.import_policy(raw((A, B)))
        store = MemoryStore(plan.staged())
        fake = FakeAPI()
        fake.overrides[A] = p.Observation(A, identity(A), "closed", "Completed", NOW)
        _, msg, store, _ = self.invoke(["6", "", "0"], store, fake)
        self.assertIn("整理候補", msg)
        self.assertFalse(store.writes)

    def test_unverified_save_is_explicit_and_not_applied(self):
        plan = p.Planner(p.State(), FakeAPI(), now=lambda: NOW)
        plan.import_policy(raw(), True)
        store = MemoryStore(plan.staged())
        fake = FakeAPI()
        fake.overrides[A] = p.Observation(A, None, code="PUBLIC_RATE_LIMIT")
        _, msg, store, _ = self.invoke(["5", p.stamp(NOW+timedelta(days=2)), "SET", "8", "EXTEND", "SAVE",
                                       "SAVE_UNVERIFIED", "0"], store, fake)
        self.assertEqual(len(store.writes), 1)
        self.assertIn("公開確認不完全", msg)
        self.assertEqual(store.state.last_applied.proposal.policy.expires_at, END)
        self.assertEqual(store.state.draft.policy.expires_at, NOW+timedelta(days=2))

    def test_unverified_save_cancel_and_unknown_not_candidate(self):
        plan = p.Planner(p.State(), FakeAPI(), now=lambda: NOW)
        plan.import_policy(raw((A, B)), True)
        store = MemoryStore(plan.staged())
        fake = FakeAPI()
        fake.overrides[A] = p.Observation(A, None, code="PUBLIC_RATE_LIMIT")
        _, msg, store, _ = self.invoke(["6", "1", "5", p.stamp(NOW+timedelta(days=2)), "SET", "8", "EXTEND", "SAVE",
                                       "cancel", "0", "DISCARD"], store, fake)
        self.assertFalse(store.writes)
        self.assertIn("確認不能（整理候補にしない）", msg)
        self.assertIn("SELECTION_INVALID", msg)

    def test_menu_discard_staged(self):
        plan = p.Planner(p.State(), FakeAPI(), now=lambda: NOW)
        plan.import_policy(raw(), True)
        plan.add([B], ("review",))
        store = MemoryStore(plan.staged())
        _, _, store, _ = self.invoke(["12", "DISCARD", "0"], store)
        self.assertIsNone(store.state.draft)
        self.assertIsNotNone(store.state.known)
        self.assertIsNotNone(store.state.last_applied)

    def test_interruption(self):
        store = MemoryStore()
        menu = p.Menu(store, FakeAPI(), read=lambda _: (_ for _ in ()).throw(EOFError()), write=lambda _: None)
        self.assertEqual(menu.run(), 1)
        self.assertFalse(store.writes)


@unittest.skipUnless(os.name == "posix", "本番CLIの保存・lockはWSL/POSIX専用")
class StoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name)/"state"

    def tearDown(self):
        self.tmp.cleanup()

    def test_save_reload_perms_and_lock(self):
        with p.LocalStore(self.path) as a:
            self.assertEqual(a.load(), p.State())
            planner = p.Planner(p.State(), FakeAPI(), now=lambda: NOW)
            planner.new(END)
            planner.add([A], ("working",))
            expected = planner.staged()
            a.save(expected)
            self.assertEqual(a.load(), expected)
            self.assertEqual((self.path/"state.json").stat().st_mode & 0o777, 0o600)
            self.assertEqual(self.path.stat().st_mode & 0o777, 0o700)
            with self.assertRaises(p.PlanError):
                with p.LocalStore(self.path):
                    self.fail("lock")
        with p.LocalStore(self.path) as b:
            self.assertEqual(b.load(), expected)

    def test_corruption_never_reinitialized(self):
        with p.LocalStore(self.path) as a:
            a.load()
            a.save(p.State())
        target = self.path/"state.json"
        target.write_bytes(b"broken")
        with p.LocalStore(self.path) as b:
            with self.assertRaises(p.PlanError):
                b.load()
        self.assertEqual(target.read_bytes(), b"broken")

    def test_symlink_state_lock_ancestor_and_permissions(self):
        other = Path(self.tmp.name)/"other"
        other.write_text("untouched")
        self.path.mkdir(mode=0o700)
        (self.path/"state.json").symlink_to(other)
        with p.LocalStore(self.path) as store:
            with self.assertRaises(p.PlanError):
                store.load()
        (self.path/"state.json").unlink()
        (self.path/"owner.lock").unlink()
        (self.path/"owner.lock").symlink_to(other)
        with self.assertRaises(p.PlanError):
            with p.LocalStore(self.path):
                pass
        self.assertEqual(other.read_text(), "untouched")
        alias = Path(self.tmp.name)/"alias"
        alias.symlink_to(self.path, target_is_directory=True)
        with self.assertRaises(p.PlanError):
            with p.LocalStore(alias/"x"):
                pass
        self.path.chmod(0o755)
        with self.assertRaises(p.PlanError):
            with p.LocalStore(self.path):
                pass

    def test_hardlink_and_insecure_file(self):
        with p.LocalStore(self.path) as a:
            a.load()
            a.save(p.State())
        target = self.path/"state.json"
        target.chmod(0o644)
        with p.LocalStore(self.path) as a:
            with self.assertRaises(p.PlanError):
                a.load()
        target.chmod(0o600)
        os.link(target, self.path/"hard")
        with p.LocalStore(self.path) as a:
            with self.assertRaises(p.PlanError):
                a.load()

    def test_pre_replace_interrupt_preserves_old(self):
        with p.LocalStore(self.path) as a:
            a.load()
            a.save(p.State())
            initial = (self.path/"state.json").read_bytes()
            plan = p.Planner(p.State(), FakeAPI(), now=lambda: NOW)
            plan.new(END)
            with patch.object(p.os, "replace", side_effect=OSError("private")):
                with self.assertRaisesRegex(p.PlanError, "STATE_SAVE_RECHECK"):
                    a.save(plan.staged())
            self.assertEqual((self.path/"state.json").read_bytes(), initial)
            self.assertEqual(sorted(x.name for x in self.path.iterdir()), ["owner.lock","state.json"])

    def test_changed_between_load_and_save_refuses(self):
        with p.LocalStore(self.path) as a:
            a.load()
            a.save(p.State())
            plan = p.Planner(p.State(), FakeAPI(), now=lambda: NOW)
            plan.new(END)
            path = self.path/"state.json"
            path.write_text(p.compact(plan.staged().payload()))
            with self.assertRaisesRegex(p.PlanError, "STATE_SAVE_RECHECK"):
                a.save(p.State())

    def test_lock_replacement_is_rejected_before_save(self):
        with p.LocalStore(self.path) as a:
            a.load()
            a.save(p.State())
            # Preserve prior inode with rename to emulate accidental restore.
            lock = self.path/"owner.lock"
            lock.rename(self.path/"previous.lock")
            lock.touch(mode=0o600)
            with self.assertRaisesRegex(p.PlanError, "STATE_SAVE_RECHECK"):
                a.save(p.State())

    def test_post_replace_fsync_failure_is_not_retried(self):
        with p.LocalStore(self.path) as a:
            a.load()
            a.save(p.State())
            plan = p.Planner(p.State(), FakeAPI(), now=lambda: NOW)
            plan.new(END)
            actual_fsync = p.os.fsync
            def fail_dir(fd):
                if fd == a.fd:
                    raise OSError("private")
                actual_fsync(fd)
            with patch.object(p.os, "fsync", side_effect=fail_dir):
                with self.assertRaisesRegex(p.PlanError, "STATE_SAVE_RECHECK"):
                    a.save(plan.staged())
            # Replacement can already have happened. Readback must not retry.
            self.assertEqual(a.load(), plan.staged())

    def test_fresh_cli_status_is_local_only(self):
        env = dict(os.environ, HOME=self.tmp.name, PYTHONUTF8="1")
        proc = subprocess.run([sys.executable, "-E", "-s", "-B", str(WD/"tools/project_standing_plan.py"), "status"],
                              env=env, capture_output=True, encoding="utf-8", timeout=10)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("remote未確認・未変更", proc.stdout)
        self.assertIn("既知policyなし", proc.stdout)


class ShortcutTest(unittest.TestCase):
    def test_fixed_entrypoint_and_no_credentials(self):
        script = (WD/"tools/project-standing-plan-shortcut.ps1").read_text()
        self.assertIn("P13 Standing policy plan.lnk", script)
        self.assertIn("/usr/bin/python3 -E -s -B $script --hold-on-exit menu", script)
        self.assertNotIn("projectctl.py", script)
        self.assertNotIn("GH_TOKEN", script)
        self.assertNotIn("Invoke-WebRequest", script)

    @unittest.skipUnless(os.name == "nt", "Windows PowerShell AST parser")
    def test_windows_powershell_ast(self):
        exe = shutil.which("powershell") or shutil.which("pwsh")
        self.assertTrue(exe, "PowerShell unavailable")
        path = str(WD/"tools/project-standing-plan-shortcut.ps1").replace("'", "''")
        command = ("$errors=$null; $tokens=$null; "
                   "[System.Management.Automation.Language.Parser]::ParseFile("
                   f"'{path}',[ref]$tokens,[ref]$errors) | Out-Null; "
                   "if ($errors.Count -ne 0) { exit 1 }")
        proc = subprocess.run([exe, "-NoProfile", "-NonInteractive", "-Command", command],
                              capture_output=True, timeout=30)
        self.assertEqual(proc.returncode, 0)



class R9StartBoundary(unittest.TestCase):
    FUTURE = NOW + timedelta(hours=12)

    def planner(self, *, start=None, end=END, keys=(A, B), t=None):
        api = FakeAPI()
        q = p.Planner(p.State(), api, now=(lambda: t[0]) if t else lambda: NOW)
        q.import_policy(raw(keys, start=self.FUTURE if start is None else start, end=end), True)
        return q, api

    def check_window(self, q, start=None, end=END):
        self.assertEqual(q.proposal.policy.not_before, self.FUTURE if start is None else start)
        self.assertEqual(q.proposal.policy.expires_at, end)
        q.validate_saving()
        p.policy_parse(p.compact(p.policy_dict(q.proposal.policy)))

    def test_review_exact_remove(self):
        q, _ = self.planner()
        q.remove([B])
        self.check_window(q)
        self.assertEqual(set(q.proposal.items()), {A})
        self.assertIn(p.dual(self.FUTURE), "\n".join(p.diff_lines(q.state.known.proposal, q.proposal)))

    def test_add(self):
        q, _ = self.planner(keys=(A,))
        q.add([B,C], ("review",))
        self.check_window(q)
        self.assertEqual(q.proposal.items()[A], frozenset(("working",)))

    def test_events(self):
        q, _ = self.planner()
        q.select_events([A,B], ("verification",))
        self.check_window(q)

    def test_expiry_extension(self):
        q, _ = self.planner()
        until = END + timedelta(days=2)
        q.expiry(until)
        self.check_window(q, end=until)
        self.assertIn("全対象の期限延長", "\n".join(p.diff_lines(q.state.known.proposal,q.proposal)))

    def test_expiry_shortening_and_rebase(self):
        q, _ = self.planner()
        until = self.FUTURE + timedelta(hours=1)
        q.expiry(until)
        self.check_window(q, end=until)
        q.expiry(until)
        self.check_window(q, end=until)

    def test_same_end_rebase(self):
        q, _ = self.planner()
        q.expiry(END)
        self.check_window(q)

    def test_active_and_near_boundary(self):
        for start in (NOW-timedelta(seconds=1), NOW, NOW+timedelta(seconds=1),
                      p.boundary(NOW),p.boundary(NOW)+timedelta(seconds=1)):
            with self.subTest(start=start):
                q,_=self.planner(start=start)
                q.remove([B])
                self.check_window(q, start=max(start,p.boundary(NOW)))

    def test_save_before_equal_and_after_start(self):
        t=[NOW]
        q,_=self.planner(t=t)
        q.remove([B])
        t[0]=self.FUTURE-timedelta(microseconds=1)
        q.validate_saving()
        for delta in (timedelta(0),timedelta(microseconds=1)):
            t[0]=self.FUTURE+delta
            with self.assertRaisesRegex(p.PlanError,"BOUNDARY_EXPIRED"):
                q.validate_saving()

    def test_short_end_refused_without_get_or_mutation(self):
        q,api=self.planner(end=self.FUTURE+timedelta(minutes=1))
        before=q.proposal, len(api.calls)
        for until in (self.FUTURE-timedelta(seconds=1),self.FUTURE):
            with self.subTest(until=until), self.assertRaisesRegex(p.PlanError,"WINDOW_INVALID"):
                q.expiry(until)
            self.assertEqual((q.proposal,len(api.calls)),before)
        self.assertIn("開始",p.ERRORS["WINDOW_INVALID"])

    def test_expired_and_insufficient_time(self):
        for end in (NOW-timedelta(seconds=1), p.boundary(NOW)):
            q,api=self.planner(start=START,end=end,keys=(A,))
            old=q.proposal
            count=len(api.calls)
            for op in (lambda: q.add([B],("working",)), lambda: q.select_events([A],("review",))):
                with self.assertRaisesRegex(p.PlanError,"WINDOW_INVALID"):
                    op()
                self.assertEqual(q.proposal,old)
                self.assertEqual(len(api.calls),count)

    def test_empty_future_and_expired_draft_only(self):
        for start,end in ((self.FUTURE,END),(START,NOW-timedelta(seconds=1))):
            q,_=self.planner(start=start,end=end)
            q.remove([A,B])
            self.assertEqual(q.proposal.policy.not_before,start)
            self.assertEqual(q.proposal.policy.expires_at,end)
            self.assertFalse(q.proposal.items())
            q.validate_saving()
            with self.assertRaises(p.PlanError):
                p.policy_parse(p.compact(p.policy_dict(q.proposal.policy)))
            if end<NOW:
                with self.assertRaisesRegex(p.PlanError,"WINDOW_INVALID"):
                    q.add([C],("working",))
            else:
                q.add([C],("working",))
                self.check_window(q)

    def test_roundtrip_cancel_batch_and_clock_rollback(self):
        t=[NOW]
        q,api=self.planner(t=t)
        q.add([C],("review",))
        q.select_events([A,B],("decision",))
        q.remove([C])
        self.check_window(q)
        saved=p.State.parse(p.compact(q.staged().payload()))
        again=p.Planner(saved,api,now=lambda: t[0])
        again.expiry(END)
        self.check_window(again)
        again.discard(saved)
        t[0]=NOW-timedelta(hours=3)
        again.remove([B])
        self.check_window(again)
        self.assertEqual(again.state.last_applied,saved.last_applied)

    def test_legacy_early_draft_warns_refuses_save_and_rebase_recovers(self):
        q,api=self.planner()
        legacy=replace(q.proposal,policy=replace(q.proposal.policy,not_before=p.boundary(NOW)))
        state=replace(q.staged(),draft=legacy)
        q=p.Planner(p.State.parse(p.compact(state.payload())),api,now=lambda: NOW)
        with self.assertRaisesRegex(p.PlanError,"BOUNDARY_BEFORE_KNOWN"):
            q.validate_saving()
        self.assertIn("前倒し", "\n".join(p.diff_lines(state.known.proposal,q.proposal)))
        q.expiry(END)
        self.check_window(q)

    @unittest.skipUnless(os.name == "posix", "WSL/POSIX保存・再起動")
    def test_disk_roundtrip_and_reedit(self):
        q,api=self.planner()
        q.remove([B])
        q.validate_saving()
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"state"
            with p.LocalStore(path) as storage:
                storage.load()
                storage.save(q.staged())
            with p.LocalStore(path) as storage:
                loaded=storage.load()
                resumed=p.Planner(loaded,api,now=lambda:NOW)
                resumed.add([C],("verification",))
                self.check_window(resumed)
                self.assertEqual(resumed.state.last_applied,q.state.last_applied)
                storage.save(resumed.staged())
            with p.LocalStore(path) as storage:
                self.assertEqual(storage.load().draft.policy.not_before,self.FUTURE)

    def test_max_duration_and_implicit_end(self):
        q,_=self.planner()
        with self.assertRaisesRegex(p.PlanError,"WINDOW_INVALID"):
            q.expiry(self.FUTURE+timedelta(days=30,microseconds=1))
        self.check_window(q)
        q.expiry(self.FUTURE+timedelta(days=30))
        self.check_window(q,end=self.FUTURE+timedelta(days=30))

    def test_menu_extension_confirmation_and_cancel(self):
        q,_=self.planner()
        state=q.staged()
        store=MemoryStore(state)
        until=END+timedelta(days=1)
        _,msg,store,_=MenuTest().invoke(["5",p.stamp(until),"SET","8","cancel","11","DISCARD","0"],store)
        self.assertFalse(store.writes)
        self.assertIn("期限延長",msg)
        _,msg,store,_=MenuTest().invoke(["5",p.stamp(until),"SET","8","EXTEND","SAVE","0"],store)
        self.assertIn(p.dual(self.FUTURE),msg)
        self.assertEqual(store.state.draft.policy.not_before,self.FUTURE)
        self.assertEqual(store.state.last_applied,state.last_applied)


class R10Communication(unittest.TestCase):
    class Drop(Response):
        def read(self,n):
            raise IncompleteRead(b"private-synthetic-response")

    class BrokenOpener(Opener):
        def __init__(self, *, phase="body", path=None, error=None, malformed=False):
            super().__init__()
            self.phase,self.path,self.error,self.malformed=phase,path,error,malformed
        def open(self,req,timeout):
            resp=super().open(req,timeout)
            path=req.full_url.removeprefix("https://api.github.com/repos/")
            if self.path is not None and path!=self.path:
                return resp
            if self.malformed:
                resp.close()
                return self.BadJson(req.full_url,{})
            if self.phase=="open":
                resp.close()
                raise self.error or HTTPException("private-synthetic-response")
            response=self.DropWithError(req.full_url,{},self.error)
            resp.close()
            return response
        class DropWithError(Response):
            def __init__(self,url,obj,error):
                super().__init__(url,obj)
                self.error=error
            def read(self,n):
                raise self.error or IncompleteRead(b"private-synthetic-response")
        class BadJson(Response):
            def read(self,n):
                return b'{"private-synthetic-response":'

    def state(self):
        q=p.Planner(p.State(),FakeAPI(),now=lambda:NOW)
        q.import_policy(raw((A,B)),True)
        q.select_events([A],("review",))
        return q.staged()

    def check_gets(self,opener):
        self.assertTrue(all(req.get_method()=="GET" and req.data is None for req,_ in opener.calls))
        self.assertFalse(any(k.lower()=="authorization" for req,_ in opener.calls for k,_ in req.header_items()))

    def test_review_exact_incomplete_read(self):
        class Fail:
            def open(self,r,timeout):
                return R10Communication.Drop(r.full_url,{})
        obs=p.PublicMetadata(opener=Fail()).observe([A])[A]
        self.assertEqual(obs.code,"PUBLIC_UNAVAILABLE")
        self.assertIsNone(obs.identity)

    def test_http_exceptions_connect_headers_body(self):
        for exc in (HTTPException("private-synthetic-response"),BadStatusLine("private-synthetic-response"),
                    RemoteDisconnected("private-synthetic-response"),IncompleteRead(b"private-synthetic-response"),TimeoutError()):
            for phase in ("open","body"):
                with self.subTest(exc=type(exc).__name__,phase=phase):
                    opener=self.BrokenOpener(phase=phase,error=exc,path=REPO)
                    result=p.PublicMetadata(opener=opener).observe([A,B])
                    self.assertEqual({o.code for o in result.values()},{"PUBLIC_UNAVAILABLE"})
                    self.assertEqual(len(opener.calls),1)
                    self.check_gets(opener)

    def test_content_failure_partial_and_continuation(self):
        opener=self.BrokenOpener(path=REPO+"/pulls/2")
        api=p.PublicMetadata(opener=opener)
        rows=api.observe([A,B,C])
        self.assertEqual(rows[A].identity,identity(A))
        self.assertIsNone(rows[B].identity)
        self.assertEqual(rows[C].identity,identity(C))
        self.assertEqual(len(opener.calls),5)
        self.check_gets(opener)

    def test_invalid_json_fixed_and_no_retry(self):
        opener=self.BrokenOpener(path=REPO+"/issues/1",malformed=True)
        rows=p.PublicMetadata(opener=opener).observe([A,B])
        self.assertEqual(rows[A].code,"JSON_INVALID")
        self.assertEqual(rows[B].identity,identity(B))
        self.assertEqual(len(opener.calls),3)

    def test_refresh_cleanup_preserve_and_continue(self):
        s=self.state()
        store=MemoryStore(s)
        opener=self.BrokenOpener(path=REPO+"/issues/1")
        api=p.PublicMetadata(opener=opener)
        code,msg,store,_=MenuTest().invoke(["4","2","1","1","6","","7","0","DISCARD"],store,api)
        self.assertEqual(code,0)
        self.assertIn("確認不能（整理候補にしない）",msg)
        self.assertIn("PUBLIC_UNAVAILABLE",msg)
        self.assertNotIn("private-synthetic-response",msg)
        self.assertEqual(store.state,s)
        self.assertFalse(store.writes)
        self.check_gets(opener)

    def test_save_recheck_failure_keeps_draft_and_owner_record(self):
        state=self.state()
        store=MemoryStore(state)
        opener=self.BrokenOpener(path=REPO+"/issues/1")
        code,msg,store,_=MenuTest().invoke(["4","2","2","8","SAVE","cancel","7","0","DISCARD"],store,p.PublicMetadata(opener=opener))
        self.assertEqual(code,0)
        self.assertIn("公開確認不完全",msg)
        self.assertNotIn("private-synthetic-response",msg)
        self.assertFalse(store.writes)
        self.assertEqual(store.state,state)
        self.check_gets(opener)

    def test_save_unverified_reloads_only_local(self):
        state=self.state()
        store=MemoryStore(state)
        opener=self.BrokenOpener(path=REPO+"/pulls/2")
        code,msg,store,_=MenuTest().invoke(["4","2","2","8","SAVE","SAVE_UNVERIFIED","0"],store,p.PublicMetadata(opener=opener))
        self.assertEqual(code,0)
        self.assertEqual(len(store.writes),1)
        after=p.State.parse(p.compact(store.state.payload()))
        self.assertEqual(after.known,state.known)
        self.assertEqual(after.last_applied,state.last_applied)
        self.assertIn("review",after.draft.items()[B])
        self.assertIn("remote未確認・未変更",msg)
        self.check_gets(opener)

    def test_interrupt_during_refresh_is_existing_interrupt(self):
        state=self.state()
        store=MemoryStore(state)
        opener=self.BrokenOpener(phase="open",error=KeyboardInterrupt(),path=REPO+"/issues/1")
        code,msg,store,_=MenuTest().invoke(["1"],store,p.PublicMetadata(opener=opener))
        self.assertEqual(code,1)
        self.assertIn("中断",msg)
        self.assertEqual(store.state,state)
        self.assertFalse(store.writes)

    def test_rate_limit_close_error_retains_no_retry(self):
        class BrokenClose(urllib.error.HTTPError):
            def close(self):
                raise HTTPException("private-synthetic-response")
        opener=Opener()
        opener.overrides[REPO]=BrokenClose("unused",429,"limit",{},io.BytesIO())
        rows=p.PublicMetadata(opener=opener).observe([A,B,C])
        self.assertEqual({r.code for r in rows.values()},{"PUBLIC_RATE_LIMIT"})
        self.assertEqual(len(opener.calls),1)
        self.check_gets(opener)

    def test_programming_error_is_not_swallowed(self):
        opener=self.BrokenOpener(phase="open",error=RuntimeError("programming error"),path=REPO)
        with self.assertRaises(RuntimeError):
            p.PublicMetadata(opener=opener).observe([A])

class R11StructuredDiagnostics(unittest.TestCase):
    class HeaderOpener(Opener):
        def __init__(self, headers_by_path=None):
            super().__init__()
            self.headers_by_path = headers_by_path or {}
        def open(self, req, timeout):
            result = super().open(req, timeout)
            path = req.full_url.removeprefix("https://api.github.com/repos/")
            result.headers = self.headers_by_path.get(path, {})
            return result

    def api(self, opener):
        return p.PublicMetadata(opener=opener, now=lambda: NOW)

    def http(self, status, headers=None):
        return urllib.error.HTTPError("not printed", status, "PRIVATE-RAW", headers or {},
                                          io.BytesIO(b"PRIVATE-RAW"))

    def test_review_six_links_five_unique_rate_limit(self):
        keys = [(REPO,25,"issue"), (OTHER,61,"issue"), (OTHER,75,"pr"),
                (OTHER,92,"issue"), (OTHER,93,"issue"), (OTHER,61,"issue")]
        op = self.HeaderOpener()
        op.overrides[REPO] = self.http(403, {"x-ratelimit-limit":"60", "x-ratelimit-remaining":"0",
                                              "x-ratelimit-reset":str(int((NOW+timedelta(minutes=22)).timestamp()))})
        api = self.api(op)
        menu = p.Menu(MemoryStore(), api, read=lambda _:"", write=lambda _:None, now=lambda:NOW)
        menu.planner.new(END)
        original = menu.planner.staged(), dict(menu.planner.history), dict(menu.planner.observations)
        msg = []
        menu.write = msg.append
        with self.assertRaises(p.PlanError) as caught:
            menu.add_targets(keys, ("working",))
        batch = caught.exception.batch
        self.assertEqual(str(caught.exception), "PUBLIC_TARGET_RECHECK")
        self.assertEqual((batch.inputs,len(batch.targets),batch.calls),(6,5,1))
        self.assertEqual(sum(o.attempted for o in batch.observations),1)
        self.assertTrue(all(o.code=="PUBLIC_RATE_LIMIT" for o in batch.observations))
        output="\n".join(msg)
        for expected in ("入力: 6件","重複・既存除外後: 5件","取得失敗: 1件","未照会: 4件",
                         "0 / 60","約22分","JST","設定案は変更していません。","PUBLIC_RATE_LIMIT"):
            self.assertIn(expected,output)
        self.assertNotIn("PRIVATE-RAW",output)
        self.assertEqual((menu.planner.staged(),menu.planner.history,menu.planner.observations),original)

    def test_success_response_zero_stops_unattempted_content_and_next_operation(self):
        reset = NOW+timedelta(minutes=15)
        now = [NOW]
        op=self.HeaderOpener({REPO:{"X-RateLimit-Remaining":"0","X-RateLimit-Limit":"60",
                                    "X-RateLimit-Reset":str(int(reset.timestamp()))}})
        api=p.PublicMetadata(opener=op,now=lambda:now[0],monotonic=lambda:(now[0]-NOW).total_seconds())
        rows=api.observe([A,B,C])
        self.assertTrue(all(not r.attempted and r.code=="PUBLIC_RATE_LIMIT" for r in rows.values()))
        self.assertEqual(api.calls,1)
        again=api.observe([A])
        self.assertEqual(api.calls,0)
        self.assertFalse(again[A].attempted)
        now[0]=reset
        op.headers_by_path.clear()
        self.assertEqual(api.observe([A])[A].identity,identity(A))
        self.assertEqual(api.calls,2)

    def test_content_zero_confirms_current_then_stops(self):
        op=self.HeaderOpener({REPO+"/issues/1":{"X-RateLimit-Remaining":"0","X-RateLimit-Limit":"60"}})
        api=self.api(op)
        rows=api.observe([A,B,C])
        self.assertEqual(rows[A].identity,identity(A))
        self.assertFalse(rows[B].attempted)
        self.assertFalse(rows[C].attempted)
        self.assertEqual(api.calls,2)

    def test_rate_unknown_and_secondary_possible(self):
        for status,h,kind in (
            (429,{},"limited_unknown"),
            (403,{"Retry-After":"120","X-RateLimit-Remaining":"12"},"secondary_possible"),
            (403,{"Retry-After":"invalid"},"limited_unknown"),
            (403,{"X-RateLimit-Remaining":"0"},"primary"),
        ):
            op=self.HeaderOpener(); op.overrides[REPO]=self.http(status,h)
            api=self.api(op); rows=api.observe([A,C])
            self.assertEqual(api.rate.kind,kind)
            self.assertEqual(rows[A].code,"PUBLIC_RATE_LIMIT")
            self.assertFalse(rows[C].attempted)
            self.assertEqual(api.calls,1)
            if kind=="secondary_possible":
                self.assertIn("約2分","\n".join(p.rate_lines(api.rate,NOW)))
        h={"X-RateLimit-Limit":"invalid\nPRIVATE","X-RateLimit-Remaining":"-3",
           "X-RateLimit-Reset":"999999999999","Retry-After":"Thu, 29 Dec 2026 01:05:03 GMT"}
        info=p.rate_info(h,NOW,429)
        self.assertIsNone(info.limit);self.assertIsNone(info.remaining);self.assertIsNone(info.reset)
        self.assertEqual(info.retry_at,NOW+timedelta(minutes=3))
        self.assertNotIn("PRIVATE","\n".join(p.rate_lines(info,NOW)))

    def test_403_denied_not_rate_limit_and_404_distinct(self):
        for status,expected in ((403,"PUBLIC_ACCESS_DENIED"),(404,"PUBLIC_NOT_FOUND"),(503,"PUBLIC_HTTP_ERROR")):
            op=self.HeaderOpener();op.overrides[REPO]=self.http(status)
            rows=self.api(op).observe([A,B,C])
            self.assertEqual(rows[A].diagnostic,expected)
            self.assertTrue(rows[A].attempted)
            self.assertFalse(rows[B].attempted)
            self.assertEqual(rows[A].stage,"repository")
            if status==403:
                self.assertFalse(rows[C].attempted)
                self.assertEqual(len(op.calls),1)
            else:
                self.assertEqual(rows[C].identity,identity(C))

    def test_timeout_connection_interrupted_response(self):
        for exc,expected,phase in (
            (TimeoutError("PRIVATE"),"PUBLIC_TIMEOUT","open"),
            (urllib.error.URLError(TimeoutError("PRIVATE")),"PUBLIC_TIMEOUT","open"),
            (OSError("PRIVATE"),"PUBLIC_CONNECTION","open"),
            (IncompleteRead(b"PRIVATE"),"PUBLIC_INTERRUPTED","body"),
            (RemoteDisconnected("PRIVATE"),"PUBLIC_INTERRUPTED","open"),
        ):
            op=R10Communication.BrokenOpener(phase=phase,error=exc,path=REPO+"/issues/1")
            rows=self.api(op).observe([A,B])
            self.assertEqual(rows[A].code,"PUBLIC_UNAVAILABLE")
            self.assertEqual(rows[A].diagnostic,expected)
            self.assertEqual(rows[B].identity,identity(B))
            self.assertNotIn("PRIVATE",p.observation_description(rows[A]))

    def test_shorted_content_length_and_response_limit(self):
        for length,expected in (("9999","PUBLIC_INTERRUPTED"),(str(p.MAX_RESPONSE+1),"PUBLIC_RESPONSE_LIMIT")):
            op=self.HeaderOpener({REPO+"/issues/1":{"Content-Length":length}})
            result=self.api(op).observe([A,B])
            self.assertEqual(result[A].diagnostic,expected)
            self.assertEqual(result[B].identity,identity(B))
        malformed=R10Communication.BrokenOpener(path=REPO+"/issues/1",malformed=True)
        self.assertEqual(self.api(malformed).observe([A])[A].diagnostic,"PUBLIC_RESPONSE")

    def test_budget_diagnostics_distinct(self):
        op=self.HeaderOpener()
        with patch.object(p,"MAX_GETS",1):
            rows=self.api(op).observe([A,B])
        self.assertEqual(rows[A].diagnostic,"PUBLIC_CALL_LIMIT")
        self.assertFalse(rows[A].attempted)
        times=iter([0,121,122,123])
        rows=p.PublicMetadata(opener=op,monotonic=lambda:next(times),now=lambda:NOW).observe([A,B])
        self.assertEqual(rows[A].diagnostic,"PUBLIC_TIME_BUDGET")
        self.assertFalse(rows[A].attempted)

    def test_repository_content_kind_and_redirect_diagnostics(self):
        op=self.HeaderOpener();op.overrides[REPO]={"id":501}
        self.assertEqual(self.api(op).observe([A])[A].diagnostic,"PUBLIC_REPOSITORY_IDENTITY")
        for field,value,diagnostic in (("number",2,"PUBLIC_CONTENT_IDENTITY"),("pull_request",{},"PUBLIC_KIND")):
            op=self.HeaderOpener()
            op.overrides[REPO+"/issues/1"]={"url":f"https://api.github.com/repos/{REPO}/issues/1",
                "html_url":p.key_url(A),"id":1,"number":1,"updated_at":p.stamp(NOW),"state":"open",
                "repository_url":f"https://api.github.com/repos/{REPO}",field:value}
            self.assertEqual(self.api(op).observe([A])[A].diagnostic,diagnostic)
        op=self.HeaderOpener();op.overrides[REPO]=self.http(301)
        self.assertEqual(self.api(op).observe([A])[A].diagnostic,"PUBLIC_REDIRECT")

    def test_partial_failure_atomic_and_retry_explicit(self):
        api=FakeAPI()
        api.overrides[B]=p.Observation(B,None,code="PUBLIC_UNAVAILABLE",
                                      diagnostic="PUBLIC_TIMEOUT")
        menu=p.Menu(MemoryStore(),api,read=lambda _:"",write=lambda _:None,now=lambda:NOW)
        menu.planner.new(END)
        old=menu.planner.staged()
        with self.assertRaises(p.PlanError):
            menu.add_targets([A,B],("working",))
        self.assertEqual(menu.planner.staged(),old)
        self.assertEqual(menu.failed_add,((A,B),("working",)))
        del api.overrides[B]
        out=[]; seq=iter(["14","cancel","14","RETRY","0","DISCARD"])
        menu.read=lambda _: next(seq);menu.write=out.append
        self.assertEqual(menu.run(),0)
        self.assertEqual(api.calls,[[A,B],[A,B]])
        self.assertEqual(set(menu.planner.proposal.items()),{A,B})
        self.assertIsNone(menu.failed_add)
        self.assertFalse(menu.store.writes)
        self.assertIn("再試行候補","\n".join(out))

    def test_identity_fence_structured_and_atomic(self):
        api=FakeAPI(); planner=p.Planner(p.State(),api,now=lambda:NOW)
        planner.new(END);planner.add([A],("working",));planner.remove([A])
        api.overrides[A]=p.Observation(A,(p.REPOSITORY_IDS[REPO],888),"other","Open",NOW)
        before=planner.staged()
        with self.assertRaisesRegex(p.PlanError,"PUBLIC_IDENTITY") as caught:
            planner.add([A,B],("review",))
        self.assertEqual(caught.exception.batch.observations[0].diagnostic,"PUBLIC_CONTENT_IDENTITY")
        self.assertEqual(planner.staged(),before)

    def test_url_bad_vs_allowlist_and_message_safe(self):
        for value,expected in (("http://bad","URL_INVALID"),("https://github.com/other/repo/issues/1","URL_NOT_ALLOWED"),
                               ("https://github.com/dj-kata/dev-workflow/issues/2147483648","URL_INVALID")):
            with self.assertRaisesRegex(p.PlanError,expected):
                p.parse_url(value)

class R12ExpiryAndMenu(unittest.TestCase):
    def menu(self, values, state=p.State(), now=lambda:NOW):
        output=[]; store=MemoryStore(state); api=FakeAPI(); prompts=[]
        seq=iter(values)
        def read(prompt):
            prompts.append(prompt)
            return next(seq)
        menu=p.Menu(store,api,read=read,write=output.append,now=now)
        return menu, output, prompts, store, api

    def test_all_presets_new_and_edit_exact_duration(self):
        for index,days in enumerate((1,3,7,14,30),1):
            with self.subTest(days=days):
                menu,out,_,store,api=self.menu([str(index),"SET"])
                menu.choose_expiry(new=True)
                w=menu.planner.proposal.policy
                self.assertEqual(w.not_before,p.boundary(NOW))
                self.assertEqual(w.expires_at-w.not_before,timedelta(days=days))
                self.assertFalse(api.calls)
                self.assertFalse(store.writes)
                self.assertIn("設定案を作成しました","\n".join(out))
                future=NOW+timedelta(hours=8)
                planner=p.Planner(p.State(),FakeAPI(),now=lambda:NOW)
                planner.import_policy(raw((A,),start=future,end=future+timedelta(days=2)),True)
                menu,out,_,store,api=self.menu([str(index),"SET"],planner.staged())
                menu.choose_expiry()
                w=menu.planner.proposal.policy
                self.assertEqual(w.not_before,future)
                self.assertEqual(w.expires_at-w.not_before,timedelta(days=days))
                self.assertEqual(w.items,planner.proposal.policy.items)
                self.assertIn("期限短縮" if days==1 else "期限延長","\n".join(out))
                self.assertFalse(api.calls)
                self.assertFalse(store.writes)

    def test_microsecond_clock_advance_30_days(self):
        ns=[NOW+timedelta(microseconds=999999)]
        menu,out,_,_,_=self.menu(["5","SET"],now=lambda:ns[0])
        original=menu.read
        def read(prompt):
            value=original(prompt)
            if value=="SET":
                ns[0]+=timedelta(seconds=2,microseconds=2)
            return value
        menu.read=read
        menu.choose_expiry(new=True)
        w=menu.planner.proposal.policy
        self.assertEqual(w.not_before,NOW+timedelta(minutes=5,seconds=1))
        self.assertEqual(w.expires_at-w.not_before,timedelta(days=30))
        # Subsequent ordinary edit may delay start, must never extend end.
        menu.planner.add([A],("working",))
        self.assertEqual(menu.planner.proposal.policy.expires_at,w.expires_at)
        self.assertGreaterEqual(menu.planner.proposal.policy.not_before,w.not_before)

    def test_jst_utc_exact_dates_and_year_leap_boundaries(self):
        self.assertEqual(p.parse_jst("2027-01-05 18:00"),p.parse_time("2027-01-05T09:00:00Z"))
        self.assertEqual(p.parse_jst("2027-01-01 00:00"),p.parse_time("2026-12-31T15:00:00Z"))
        self.assertEqual(p.parse_jst("2028-02-29 00:00:02"),p.parse_time("2028-02-28T15:00:02Z"))
        for bad in ("2027-02-29 18:00","2027-01-05 24:00","2027-04-31 01:00",
                    "2027-1-5 18:00","2027-01-05T18:00","2027-01-05 18:00 JST",
                    "0001-01-01 00:00"):
            with self.subTest(bad=bad),self.assertRaisesRegex(p.PlanError,"TIME_INVALID"):
                p.parse_jst(bad)
        for values in (["6","2027-01-05 18:00","SET"],["7","2027-01-05T09:00:00Z","SET"],
                       ["2027-01-05T09:00:00Z","SET"]):
            menu,out,_,store,api=self.menu(values)
            menu.choose_expiry(new=True)
            self.assertEqual(menu.planner.proposal.policy.expires_at,p.parse_time("2027-01-05T09:00:00Z"))
            output="\n".join(out)
            self.assertIn("2027-01-05 18:00:00",output)
            self.assertIn("2027-01-05T09:00:00Z",output)
            self.assertFalse(store.writes)
            self.assertFalse(api.calls)

    def test_before_start_beyond_thirty_days_refused_before_mutation(self):
        start=p.boundary(NOW)
        for end in (start-timedelta(seconds=1),start,start+timedelta(days=30,microseconds=1)):
            menu,out,_,store,api=self.menu(["7",p.stamp(end)])
            with self.assertRaisesRegex(p.PlanError,"WINDOW_INVALID"):
                menu.choose_expiry(new=True)
            self.assertIsNone(menu.planner.proposal)
            self.assertFalse(store.writes)
            self.assertFalse(api.calls)

    def test_enter_or_cancel_no_mutation(self):
        for values in ([""],["0"],["3",""],["6",""],["7",""],["7",p.stamp(END),"cancel"]):
            menu,out,_,store,api=self.menu(values)
            menu.choose_expiry(new=True)
            self.assertIsNone(menu.planner.proposal)
            self.assertIn("取消","\n".join(out))
            self.assertFalse(store.writes)
            self.assertFalse(api.calls)

    def test_expired_preview_refused_without_silent_rebase(self):
        ns=[NOW]
        menu,out,_,_,_=self.menu(["5","SET"],now=lambda:ns[0])
        original=menu.read
        def read(prompt):
            value=original(prompt)
            if value=="SET":
                ns[0]+=timedelta(minutes=6)
            return value
        menu.read=read
        with self.assertRaisesRegex(p.PlanError,"BOUNDARY_EXPIRED"):
            menu.choose_expiry(new=True)
        self.assertIsNone(menu.planner.proposal)

    def test_expired_saved_and_rebase_future(self):
        planner=p.Planner(p.State(),FakeAPI(),now=lambda:NOW)
        planner.import_policy(raw((A,),end=NOW-timedelta(seconds=1)),True)
        menu,out,_,_,api=self.menu(["1","SET"],planner.staged())
        menu.choose_expiry()
        self.assertEqual(menu.planner.proposal.policy.not_before,p.boundary(NOW))
        self.assertEqual(menu.planner.proposal.policy.expires_at-p.boundary(NOW),timedelta(days=1))
        self.assertEqual(menu.planner.proposal.items(),planner.proposal.items())
        self.assertFalse(api.calls)

    def test_overview_local_only_feedback_and_no_repeated_prompt(self):
        menu,out,prompts,store,api=self.menu(["10","3","SET","2",p.key_url(A),p.key_url(C),"","1",
                                                   "7","8","SAVE","0"])
        self.assertEqual(menu.run(),0)
        output="\n".join(out)
        self.assertIn("対象: 2件 / 2リポジトリ",output)
        self.assertIn("残り約7日0時間",output)
        self.assertNotIn("残り 7日",output)
        self.assertIn("未保存・GitHub未反映",output)
        self.assertIn("保存済みローカル・GitHub未反映",output)
        self.assertIn("差分確認完了",output)
        self.assertIn("ローカル案を保存しました",output)
        self.assertNotIn("> ",prompts)
        self.assertEqual(api.calls,[[A,C],[A,C]])  # only add AND save, no overview GET
        self.assertEqual(len(store.writes),1)
        self.assertEqual(store.state.draft.policy.expires_at-p.boundary(NOW),timedelta(days=7))

    def test_change_delete_discard_feedback(self):
        planner=p.Planner(p.State(),FakeAPI(),now=lambda:NOW);planner.import_policy(raw((A,B,C)),True)
        planner.select_events([A],("review",))
        saved=planner.staged()
        menu,out,_,store,api=self.menu(["4","1","2","4","1","2","3","2","REMOVE",
                                           "11","DISCARD","12","DISCARD","15","0"],saved)
        self.assertEqual(menu.run(),0)
        output="\n".join(out)
        self.assertIn("許可イベント変更: 1件",output)
        self.assertIn("許可イベント変更: 0件",output)
        self.assertIn("ローカル案から削除: 1件",output)
        self.assertIn("未保存変更を破棄しました",output)
        self.assertIn("保存済みローカル案",output)
        self.assertIn("Secret実値",output)
        self.assertEqual(store.state.known,saved.known)
        self.assertEqual(store.state.last_applied,saved.last_applied)
        self.assertIsNone(store.state.draft)
        self.assertFalse(api.calls)

    def test_multiline_cancel_eof_interrupt(self):
        for read_values in ([p.key_url(A),"CANCEL"],[p.key_url(A),""]):
            menu,out,prompts,_,_=self.menu(read_values)
            value=menu.multiline("URL",100,1000)
            self.assertEqual(value,None if read_values[-1]=="CANCEL" else p.key_url(A))
            self.assertNotIn("> ",prompts)
        for exc in (EOFError(),KeyboardInterrupt()):
            menu,out,_,store,api=self.menu(["10","1","SET","2",p.key_url(A)])
            original=menu.read
            def read(prompt):
                try:
                    return original(prompt)
                except StopIteration:
                    raise exc
            menu.read=read
            self.assertEqual(menu.run(),1)
            self.assertFalse(store.writes)
            self.assertFalse(api.calls)

    def test_extension_set_and_save_confirmation(self):
        planner=p.Planner(p.State(),FakeAPI(),now=lambda:NOW);planner.import_policy(raw((A,)),True)
        state=planner.staged()
        menu,out,_,store,api=self.menu(["5","5","SET","8","cancel","0","DISCARD"],state)
        self.assertEqual(menu.run(),0)
        self.assertFalse(store.writes)
        self.assertFalse(api.calls)
        self.assertIn("期限延長","\n".join(out))
        self.assertEqual(store.state,state)


if __name__ == "__main__":
    unittest.main()
