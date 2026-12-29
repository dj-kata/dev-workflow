"""P13 A1a synthetic fixtures: no live GitHub or credentials."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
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
    return (501 if key[0] == REPO else 502, key[1] + (10000 if key[2] == "pr" else 0))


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
            value = {"full_name": repo, "id": rid, "html_url": f"https://github.com/{repo}",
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
            fake.overrides[REPO] = {"full_name": REPO, "id": 501, "html_url": f"https://github.com/{REPO}",
                                     "private": False, "visibility": "public", **change}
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
                "title": "safe", "updated_at": p.stamp(NOW), "base": {"repo": {"full_name": REPO, "id": 501, "private": False}}}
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
        self.api.overrides[A] = p.Observation(A, (501, 1999), "replacement", "Open", NOW)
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
        self.api.overrides[A] = p.Observation(A, (501, 999), "replacement", "Open", NOW)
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
            "10", p.stamp(END), "2", p.key_url(A), p.key_url(C), p.key_url(A), "", "1",
            "7", "8", "SAVE", "0"])
        self.assertEqual(code, 0)
        self.assertEqual(len(store.writes), 1)
        self.assertEqual(set(store.state.draft.items()), {A, C})
        self.assertIn("重複維持 1件", msg)
        self.assertIn("remote未確認・未変更", msg)

    def test_menu_cancel_and_no_implicit_event_expansion(self):
        code, msg, store, api = self.invoke(["10", p.stamp(END), "2", p.key_url(A), "", "", "11", "DISCARD", "0"])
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
        _, msg, store, _ = self.invoke(["5", p.stamp(NOW+timedelta(days=2)), "8", "cancel", "0", "DISCARD"], store)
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
        _, msg, store, _ = self.invoke(["5", p.stamp(NOW+timedelta(days=2)), "8", "EXTEND", "SAVE",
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
        _, msg, store, _ = self.invoke(["6", "1", "5", p.stamp(NOW+timedelta(days=2)), "8", "EXTEND", "SAVE",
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


if __name__ == "__main__":
    unittest.main()
