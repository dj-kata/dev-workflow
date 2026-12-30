"""A1b-1 owner-local synthetic acceptance. No real token/API/configuration."""
from datetime import timedelta
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from urllib.error import HTTPError

from tools import project_standing_plan as p
from tools import project_standing_remote as r
from test_project_standing_plan import FakeAPI, MemoryStore, NOW, A, raw

TOKEN = "github_pat_" + "SyntheticOnly" * 4
SECRET_CANARY = "CANARY_RAW_NEVER_DISPLAY"
INIT = {"version": 1, "intake": [88, 99], "baseline": None, "attempted": [], "pending": None}


def fixture():
    meta = {"name": r.POLICY, "created_at": p.stamp(NOW), "updated_at": p.stamp(NOW)}
    values = [{"name": n, "value": "true"} for n in r.READY_FLAGS]
    values.append({"name": r.STANDING, "value": "false"})
    return {
        "/user": {"id": r.OWNER_ID, "login": "dj-kata", "type": "User"},
        r.ROOT: {"id": r.REPO_ID, "owner": {"id": r.OWNER_ID, "login": "dj-kata"},
                 "full_name": "dj-kata/dev-workflow", "visibility": "public",
                 "private": False, "default_branch": "main"},
        r.MAIN: {"ref": "refs/heads/main", "url": r.API + r.ROOT + "/git/refs/heads/main",
                 "object": {"type": "commit", "sha": "a"*40}},
        r.WORKFLOW: {"id": r.WORKFLOW_ID, "path": ".github/workflows/project-requests.yml",
                     "url": r.API + r.ROOT + f"/actions/workflows/{r.WORKFLOW_ID}", "state": "active"},
        r.ENV: {"id": 123, "name": "project-requests", "url": r.API + r.ENV},
        r.ROOT + "/actions/variables?per_page=30&page=1":
            {"total_count": len(values), "variables": values},
        r.ENV + "/variables?per_page=30&page=1": {"total_count": 0, "variables": []},
        r.ENV + "/secrets?per_page=100&page=1": {"total_count": 0, "secrets": []},
    }, meta


class Response(io.BytesIO):
    status = 200
    def __init__(self, url, value, remaining):
        buf = json.dumps(value).encode() if not isinstance(value, bytes) else value
        super().__init__(buf)
        self.url = url
        self.headers = {"Content-Length": str(len(buf)),
                        "X-RateLimit-Limit": "5000", "X-RateLimit-Remaining": str(remaining),
                        "X-RateLimit-Reset": str(int((NOW+timedelta(hours=1)).timestamp())),
                        "X-RateLimit-Resource": "core"}
    def geturl(self):
        return self.url


class FakeOpener:
    def __init__(self, values):
        self.values = values
        self.paths = []
        self.seen = []
        self.redirect = False
        self.remaining = 5000
    def open(self, req, timeout):
        assert req.get_method() == "GET" and req.data is None
        assert req.get_header("Authorization") == "Bearer " + TOKEN
        path = req.full_url.removeprefix(r.API)
        assert r.allowed_path(path)
        self.paths.append(path)
        self.remaining -= 1
        obj = self.values[path]
        if isinstance(obj, Exception):
            raise obj
        if callable(obj):
            obj = obj(self.paths.count(path))
        return Response("https://other.invalid/" if self.redirect else req.full_url, obj, self.remaining)


def adapter(opener, *, credential=lambda: TOKEN, now=lambda: NOW, mono=lambda: 10):
    return r.ReadOnlyAdapter(credential=credential, opener=opener, monotonic=mono,
                             budget=p.ApiBudget(now=now, monotonic=mono))


class SnapshotTests(unittest.TestCase):
    def test_initial_snapshot_distinguishes_approval_from_policy(self):
        data, _ = fixture()
        op = FakeOpener(data)
        api = adapter(op)
        with api.session() as read:
            result = r.observe(read, now=lambda: NOW)
        self.assertEqual(api.calls, 9)
        self.assertEqual(op.paths.count(r.MAIN), 2)
        self.assertTrue(result.individual_ready_flags)
        self.assertFalse(result.policy_present)
        labels = dict(local_draft=False, known_record=False, last_applied=False)
        self.assertEqual(r.classification(result, **labels), "INITIAL_DISABLED_ENV_ABSENT_OBSERVED")
        lines = "\n".join(r.snapshot_lines(result, adapter=api, **labels))
        self.assertIn("Secret実値・repo/組織側の代替Secret", lines)
        self.assertIn("専用読取認証 GET試行 9", lines)
        self.assertNotIn(TOKEN, lines)
        self.assertNotIn("a"*40, lines)
        for state in ("true", "unknown"):
            from dataclasses import replace
            altered = replace(result, standing=state)
            self.assertTrue(r.classification(altered, **labels).startswith("HOLD"))
        from dataclasses import replace
        self.assertEqual(r.classification(replace(result, policy_present=True), **labels),
                         "DISABLED_POLICY_METADATA_ONLY")
        self.assertEqual(r.classification(result, local_draft=True, known_record=False,
                                          last_applied=False), "DISABLED_LOCAL_OR_REMOTE_RECHECK")

    def test_no_provider_zero_get_and_no_path_probe(self):
        f, _ = fixture()
        op = FakeOpener(f)
        api = adapter(op, credential=r.dedicated_credential)
        with self.assertRaisesRegex(r.RemoteStop, "REMOTE_AUTH_NOT_CONFIGURED"):
            r.inspect(api, None, home=Path("/not-read"))
        self.assertEqual(op.paths, [])
        self.assertEqual(api.calls, 0)
        api = adapter(op, credential=lambda: "Bearer " + SECRET_CANARY)
        with self.assertRaisesRegex(r.RemoteStop, "REMOTE_CREDENTIAL_INVALID") as e:
            with api.session():
                pass
        self.assertNotIn(SECRET_CANARY, str(e.exception))
        self.assertEqual(op.paths, [])

    def test_owner_repo_workflow_environment_and_main_change(self):
        for path, key, bad in (("/user","id",True), (r.ROOT,"private",True),
                               (r.ROOT,"id",777), (r.WORKFLOW,"id",654),
                               (r.ENV,"url","https://example.invalid")):
            data, _ = fixture()
            data[path][key] = bad
            op = FakeOpener(data)
            with self.subTest(path=path,key=key), adapter(op).session() as read:
                with self.assertRaisesRegex(r.RemoteStop, "REMOTE_OWNER_UNVERIFIED|REMOTE_IDENTITY"):
                    r.observe(read)
        data, _ = fixture()
        original = data[r.MAIN]
        data[r.MAIN] = lambda calls: original if calls == 1 else dict(original,
            object={"type":"commit","sha":"b"*40})
        with adapter(FakeOpener(data)).session() as read:
            with self.assertRaisesRegex(r.RemoteStop, "REMOTE_MAIN_CHANGED"):
                r.observe(read)

    def test_complete_list_absence_and_partial_404_never_absence(self):
        key = r.ENV+"/secrets?per_page=100&page=1"
        for code in (401,403,404,429):
            data, _ = fixture()
            data[key] = HTTPError(r.API+key,code,SECRET_CANARY,{},None)
            with self.subTest(code=code), adapter(FakeOpener(data)).session() as read:
                with self.assertRaisesRegex(r.RemoteStop,"REMOTE_ACCESS_UNVERIFIED|REMOTE_QUOTA_RECHECK") as e:
                    r.observe(read)
                self.assertNotIn(SECRET_CANARY, str(e.exception))
        data, meta = fixture()
        data[key] = {"total_count":1, "secrets":[meta]}
        with adapter(FakeOpener(data)).session() as read:
            self.assertTrue(r.observe(read).policy_present)
        for obj in ({"total_count":2,"secrets":[meta]},
                    {"total_count":2,"secrets":[meta,dict(meta,name=meta["name"].lower())]},
                    {"total_count":501,"secrets":[]},
                    {"total_count":True,"secrets":[]}, b'{"total_count":0,"total_count":1,"secrets":[]}'):
            data, _ = fixture()
            data[key] = obj
            with self.subTest(obj=type(obj)), adapter(FakeOpener(data)).session() as read:
                with self.assertRaisesRegex(r.RemoteStop,"REMOTE_PAGINATION_UNVERIFIED|REMOTE_SCHEMA"):
                    r.observe(read)

    def test_pages_fixed_query_and_duplicate_cross_page(self):
        data, meta = fixture()
        endpoint = r.ENV+"/secrets"
        page1 = [{"name": f"OTHER_{i}", "value": SECRET_CANARY} for i in range(100)]
        data[endpoint+"?per_page=100&page=1"] = {"total_count":101, "secrets":page1}
        data[endpoint+"?per_page=100&page=2"] = {"total_count":101,"secrets":[meta]}
        op = FakeOpener(data)
        api = adapter(op)
        with api.session() as read:
            self.assertTrue(r.observe(read).policy_present)
        self.assertEqual(api.calls, 10)
        self.assertIn(endpoint+"?per_page=100&page=2", op.paths)
        for wrong in ({"total_count":102,"secrets":[meta]},
                      {"total_count":101,"secrets":[page1[0]]},
                      {"total_count":101,"secrets":[]}):
            data[endpoint+"?per_page=100&page=2"] = wrong
            with adapter(FakeOpener(data)).session() as read:
                with self.assertRaisesRegex(r.RemoteStop,"REMOTE_PAGINATION_UNVERIFIED"):
                    r.observe(read)

    def test_shadow_unknown_flag_and_recovery(self):
        data, _ = fixture()
        env_key = r.ENV+"/variables?per_page=30&page=1"
        data[env_key] = {"total_count":1,"variables":[{"name":r.STANDING.lower(),"value":"false"}]}
        with adapter(FakeOpener(data)).session() as read:
            with self.assertRaisesRegex(r.RemoteStop,"REMOTE_VARIABLE_SHADOW"):
                r.observe(read)
        data, meta = fixture()
        data[r.ROOT+"/actions/variables?per_page=30&page=1"]["variables"][-1]["value"] = "False"
        with adapter(FakeOpener(data)).session() as read:
            self.assertEqual(r.observe(read).standing, "unknown")
        data, meta = fixture()
        data[r.ENV+"/secrets?per_page=100&page=1"] = {
            "total_count":1,"secrets":[dict(meta,name=r.RECOVERY)]}
        with adapter(FakeOpener(data)).session() as read:
            result = r.observe(read)
        self.assertEqual(r.classification(result,local_draft=False,known_record=False,last_applied=False),
                         "HOLD_REMOTE_UNVERIFIED")

    def test_fixed_endpoint_reject_redirect_and_no_retry(self):
        data, _ = fixture()
        op = FakeOpener(data)
        api = adapter(op)
        with api.session() as read:
            for path in (r.ROOT+"/actions/secrets", "/repos/x/y", "https://api.github.com/user",
                         r.ENV+"/secrets/"+r.POLICY, r.ENV+"/variables?per_page=100&page=1",
                         r.MAIN+"?x=1"):
                with self.subTest(path=path), self.assertRaisesRegex(r.RemoteStop,"REMOTE_PATH"):
                    read(path)
            self.assertEqual(op.paths, [])
            op.redirect = True
            with self.assertRaisesRegex(r.RemoteStop,"REMOTE_RESPONSE_UNVERIFIED"):
                read("/user")
        self.assertEqual(op.paths, ["/user"])

    def test_budget_stop_before_get_and_after_first_required_get(self):
        data, _ = fixture()
        op = FakeOpener(data)
        api = adapter(op)
        api.budget.observe(Response("unused",{}, 8).headers,200)
        with api.session() as read:
            with self.assertRaisesRegex(r.RemoteStop,"REMOTE_QUOTA_RECHECK"):
                r.observe(read)
        self.assertFalse(op.paths)
        api = adapter(op)
        op.remaining = 2
        with api.session() as read:
            with self.assertRaisesRegex(r.RemoteStop,"REMOTE_QUOTA_RECHECK"):
                r.observe(read)
        self.assertEqual(op.paths, ["/user"])


@unittest.skipUnless(os.name == "posix", "P12/P13 owner-only POSIX lock fixture")
class OwnerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home=Path(temp.name)
        self.p12=self.home/".local/state/dev-workflow-p12"
        self.p12.mkdir(mode=0o700,parents=True)
        self.state=self.p12/"state.json"
        self.lock=self.p12/"owner.lock"
        self.lock.touch(mode=0o600)
        self.state.write_text(json.dumps(INIT),encoding="utf-8")
        self.state.chmod(0o600)
        self.p13=self.home/".local/state/dev-workflow-p13-plan"

    def snapshot(self):
        return [(f.name,f.read_bytes(),f.stat().st_ino,f.stat().st_mode)
                for f in sorted(self.p12.iterdir())]

    def test_entrypoint_remote_status_and_state_untouched(self):
        before = self.snapshot()
        data, _ = fixture()
        op=FakeOpener(data)
        api=adapter(op)
        commands=iter(["18","7","0"])
        out=[]
        with p.LocalStore(self.p13) as store:
            menu=p.Menu(store,FakeAPI(),read=lambda _:next(commands),write=out.append,
                        now=lambda:NOW,remote_adapter=api,remote_home=self.home)
            saved=menu.planner.staged()
            self.assertEqual(menu.run(),0)
            self.assertEqual(menu.planner.staged(), saved)
            self.assertFalse((self.p13/"state.json").exists())
            self.assertFalse((self.p13/r.FUTURE_JOURNAL).exists())
            self.assertFalse(menu.planner.api.calls)
        result="\n".join(out)
        self.assertIn("INITIAL_DISABLED_ENV_ABSENT_OBSERVED",result)
        self.assertIn("実設定変更なし",result)
        self.assertNotIn(TOKEN,result)
        self.assertEqual(before,self.snapshot())
        self.assertEqual(api.calls,9)

    def test_pending_unknown_missing_foreign_lock_and_future_fence(self):
        import fcntl
        for label,data in (("LOCAL_P12_PENDING",dict(INIT,pending={"stage":"reserved"})),
                           ("LOCAL_P12_UNVERIFIED",dict(INIT,version=2))):
            self.state.write_text(json.dumps(data),encoding="utf-8")
            api=adapter(FakeOpener(fixture()[0]))
            with p.LocalStore(self.p13) as store:
                with self.assertRaisesRegex(r.RemoteStop,label):
                    r.inspect(api,store,home=self.home)
            self.assertEqual(api.calls,0)
        self.state.write_text(json.dumps(INIT),encoding="utf-8")
        with self.lock.open("rb") as ld:
            fcntl.flock(ld,fcntl.LOCK_EX|fcntl.LOCK_NB)
            api=adapter(FakeOpener(fixture()[0]))
            with p.LocalStore(self.p13) as store:
                with self.assertRaisesRegex(r.RemoteStop,"LOCAL_P12_BUSY"):
                    r.inspect(api,store,home=self.home)
            self.assertEqual(api.calls,0)
        self.lock.unlink()
        with p.LocalStore(self.p13) as store:
            api=adapter(FakeOpener(fixture()[0]))
            with self.assertRaisesRegex(r.RemoteStop,"LOCAL_P12_UNVERIFIED"):
                r.inspect(api,store,home=self.home)
            self.assertFalse(self.lock.exists())
            self.lock.touch(mode=0o600)
            (self.p13/r.FUTURE_JOURNAL).write_text("{}",encoding="utf-8")
            with self.assertRaisesRegex(r.RemoteStop,"LOCAL_A1B_JOURNAL_HOLD"):
                r.inspect(api,store,home=self.home)
            self.assertEqual(api.calls,0)
            self.assertTrue((self.p13/r.FUTURE_JOURNAL).exists())

    def test_p12_mutation_between_gets_refuses_snapshot(self):
        original=fixture()[0]
        old=original[r.MAIN]
        def swap(n):
            if n==2:
                self.state.write_text(json.dumps(dict(INIT,pending={"stage":"posted"})),encoding="utf-8")
            return old
        original[r.MAIN]=swap
        with p.LocalStore(self.p13) as store:
            api=adapter(FakeOpener(original))
            with self.assertRaisesRegex(r.RemoteStop,"LOCAL_P12_UNVERIFIED"):
                r.inspect(api,store,home=self.home)
        self.assertEqual(api.calls,9)

    def test_real_menu_default_without_auth_no_get_no_p12_probe(self):
        self.state.unlink()
        self.lock.unlink()
        out=[]; commands=iter(["18","0"])
        with p.LocalStore(self.p13) as store:
            m=p.Menu(store,FakeAPI(),read=lambda _:next(commands),write=out.append,now=lambda:NOW)
            self.assertEqual(m.run(),0)
        self.assertIn("REMOTE_AUTH_NOT_CONFIGURED","\n".join(out))
        self.assertIn("GET試行: 0","\n".join(out))
        self.assertFalse(self.lock.exists())
        self.assertFalse(self.state.exists())


    def test_integrated_candidate_remote_diff_save_and_restart(self):
        from unittest.mock import patch
        from test_project_standing_plan import B
        from test_project_standing_candidates import body, c

        before = self.snapshot()
        public = FakeAPI()
        remote = adapter(FakeOpener(fixture()[0]))
        commands = iter(["17", body((A, B)), "END P21TEST", "ALL",
                         "SUGGESTED SUGGESTED", "IMPORT_CANDIDATES",
                         "18", "7", "8", "SAVE", "16", "0"])
        out = []
        with patch.object(c, "_nonce", return_value="P21TEST"), p.LocalStore(self.p13) as store:
            menu = p.Menu(store, public, read=lambda _: next(commands), write=out.append,
                          now=lambda: NOW, remote_adapter=remote, remote_home=self.home)
            self.assertEqual(menu.run(), 0)
            self.assertEqual(list(commands), [])
            saved = store.load()
            self.assertEqual(set(saved.draft.items()), {A, B})
            self.assertIsNone(saved.known)
            self.assertIsNone(saved.last_applied)
            self.assertFalse((self.p13 / r.FUTURE_JOURNAL).exists())
        self.assertEqual(remote.calls, 9)
        self.assertEqual([set(keys) for keys in public.calls], [{A, B}] * 3)
        text = "\n".join(out)
        self.assertIn("DISABLED_LOCAL_OR_REMOTE_RECHECK", text)
        self.assertIn("ローカル案を保存", text)
        self.assertNotIn(TOKEN, text)
        self.assertIn("17. AI候補JSON一括取込（ローカル案のみ）", text)
        self.assertIn("18. 本人用remote状態観測（読取のみ）", text)

        # A new menu process/session sees the saved draft but not old
        # public observations; no provider must stop without remote GET.
        public2 = FakeAPI()
        remote2 = adapter(FakeOpener(fixture()[0]), credential=r.dedicated_credential)
        commands = iter(["16", "18", "0"])
        out = []
        with p.LocalStore(self.p13) as store:
            menu = p.Menu(store, public2, read=lambda _: next(commands), write=out.append,
                          now=lambda: NOW, remote_adapter=remote2, remote_home=self.home)
            self.assertEqual(menu.run(), 0)
            self.assertEqual(store.load(), saved)
            self.assertEqual(list(commands), [])
        text = "\n".join(out)
        self.assertEqual(text.count("前回観測なし"), 2)
        self.assertIn("REMOTE_AUTH_NOT_CONFIGURED", text)
        self.assertEqual(remote2.calls, 0)
        self.assertEqual(public2.calls, [])
        self.assertEqual(before, self.snapshot())


class BoundaryTests(unittest.TestCase):
    def test_boundary_only_maintains_end_scope_identity_and_cancellation(self):
        api=FakeAPI()
        planner=p.Planner(p.State(),api,now=lambda:NOW)
        planner.import_policy(raw(),True)
        for confirm in ("cancel","SET"):
            out=[]
            commands=iter(["5","8",confirm,"0","DISCARD"] if confirm=="SET" else
                          ["5","8",confirm,"0"])
            store=MemoryStore(planner.staged())
            m=p.Menu(store,api,read=lambda _:next(commands),write=out.append,now=lambda:NOW)
            before=m.planner.proposal
            self.assertEqual(m.run(),0)
            after=m.planner.proposal
            self.assertEqual(after.policy.expires_at,before.policy.expires_at)
            self.assertEqual(after.items(),before.items())
            self.assertEqual(after.identities,before.identities)
            self.assertEqual(after.policy.not_before,
                             p.boundary(NOW) if confirm=="SET" else before.policy.not_before)
            self.assertFalse(store.writes)

    def test_too_short_remaining_no_silent_renew(self):
        api=FakeAPI()
        planner=p.Planner(p.State(),api,now=lambda:NOW)
        planner.import_policy(raw(end=NOW+timedelta(minutes=3)),True)
        store=MemoryStore(planner.staged())
        commands=iter(["5","8","0"])
        out=[]
        m=p.Menu(store,api,read=lambda _:next(commands),write=out.append,now=lambda:NOW)
        self.assertEqual(m.run(),0)
        self.assertIn("WINDOW_INVALID","\n".join(out))
        self.assertEqual(m.planner.staged(),store.state)
        self.assertFalse(store.writes)
