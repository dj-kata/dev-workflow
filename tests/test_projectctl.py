"""Owner approval CLI tests: fake GitHub only, no real settings or requests."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from urllib.parse import urlsplit, parse_qs
from unittest.mock import Mock, patch

from tools import projectctl as ctl
from tools.project_request_ingress import APP_ID, APP_SLUG, APPROVAL_PREFIX, REQUEST_PREFIX

NOW = datetime(2026, 12, 28, 8, 0, tzinfo=timezone.utc)
REV = ctl.stamp(NOW - timedelta(hours=2))
META = [ctl.stamp(NOW - timedelta(days=2)), ctl.stamp(NOW - timedelta(days=1))]
SHA = "a"*40
INTAKE = 48
IID = 12345
ROOT = ctl.ROOT
REPO = ctl.REPOSITORY


class Clock:
    def __init__(self):
        self.now = NOW

    def __call__(self):
        return self.now


def request(ident=101, created=None, **fields):
    values = dict(repository=REPO, number=51, kind="issue", event="resume",
                  expected_revision=REV, expected_status="in_progress",
                  expected_category="theme", expected_action="review",
                  expected_next_step_code="review", resolved_action="review",
                  next_step_code="resume", apply=True, authorization="individual",
                  reported_agent="dot")
    values.update(fields)
    created = ctl.stamp(created or NOW - timedelta(minutes=5))
    return dict(id=ident, body=REQUEST_PREFIX + json.dumps(values, separators=(",", ":")),
                user=dict(id=ctl.OWNER_ID, login=ctl.OWNER_LOGIN, type="User"),
                author_association="OWNER", performed_via_github_app=dict(id=APP_ID, slug=APP_SLUG),
                url=f"{ctl.API}/{ROOT}/issues/comments/{ident}",
                issue_url=f"{ctl.API}/{ROOT}/issues/{INTAKE}",
                created_at=created, updated_at=created)


def approval(ident, req, body=None):
    import hashlib
    result = request(ident, created=NOW)
    result["performed_via_github_app"] = None
    result["body"] = body or APPROVAL_PREFIX + json.dumps(dict(request_id=req["id"],
        digest=hashlib.sha256(req["body"].encode()).hexdigest()), separators=(",", ":"))
    return result


class FakeGh:
    def __init__(self, clock):
        self.clock = clock
        self.main = SHA
        self.metadata = deepcopy(META)
        self.recovery_present = False
        self.active = set()
        self.comments = [request()]
        self.write_log = []
        self.calls = []
        self.owner_id = ctl.OWNER_ID
        self.targets = {51: self.issue(51), 52: self.issue(52)}
        self.vars = {
            "PROJECT_AUTOMATION_ENABLED": "true", "PROJECT_REQUESTS_ENABLED": "true",
            "PROJECT_REQUESTS_ENV_READY": "true", "PROJECT_REQUESTS_APPROVAL_READY": "true",
            "PROJECT_REQUEST_LEDGER_ISOLATED": "true", "PROJECT_REQUEST_LEDGER_MODE": "free-private-witness",
            "PROJECT_REQUEST_LEDGER_FREE_RISK_ACCEPTED": "true",
            "PROJECT_REQUEST_LEDGER_PROTECTED": "false",
            "PROJECT_REQUESTS_NOT_BEFORE": ctl.stamp(NOW-timedelta(hours=1)),
            "PROJECT_REQUESTS_APPLY_NOT_BEFORE": ctl.stamp(NOW-timedelta(minutes=30)),
            "PROJECT_AUTOMATION_APPLY_ENABLED": "true", "PROJECT_REQUESTS_APPLY_ENABLED": "true",
            "PROJECT_REQUEST_ISSUE_NUMBER": str(INTAKE), "PROJECT_REQUEST_ISSUE_ID": str(IID),
            "PROJECT_REQUESTS_STANDING_ENABLED": "true", "PROJECT_REQUESTS_SCHEDULE_ENABLED": "true",
        }
        self.env_vars = {}
        self.set_hook = None
        self.post_hook = None

    def issue(self, number, **overrides):
        data = dict(id=123456+number, number=number, state="open", updated_at=REV,
                    url=f"{ctl.API}/{ROOT}/issues/{number}",
                    repository_url=f"{ctl.API}/{ROOT}")
        data.update(overrides)
        return data

    def get(self, endpoint, *, timeout=45):
        self.calls.append(endpoint)
        split = urlsplit(endpoint)
        path = split.path
        query = parse_qs(split.query)
        page = int(query.get("page", ["1"])[0])
        if path == "user":
            result = dict(id=self.owner_id, login=ctl.OWNER_LOGIN, type="User")
        elif path == ROOT:
            result = dict(id=ctl.REPO_ID, full_name=REPO, private=False, visibility="public",
                          default_branch="main", owner=dict(id=ctl.OWNER_ID, login=ctl.OWNER_LOGIN))
        elif path == ROOT+"/git/ref/heads/main":
            result = dict(ref="refs/heads/main", url=f"{ctl.API}/{ROOT}/git/refs/heads/main",
                          object=dict(type="commit", sha=self.main))
        elif path in (ROOT+"/actions/variables", ctl.ENV_ROOT+"/variables"):
            values = self.vars if path == ROOT+"/actions/variables" else self.env_vars
            rows = [dict(name=k, value=v) for k,v in values.items()]
            result = dict(total_count=len(rows), variables=rows[(page-1)*100:page*100])
        elif path == ctl.ENV_ROOT+"/secrets":
            rows = [] if self.metadata is None else [
                dict(name=ctl.SECRET, created_at=self.metadata[0], updated_at=self.metadata[1])]
            if self.recovery_present:
                rows.append(dict(name="PROJECT_REQUEST_WITNESS_RECOVERY",
                    created_at=META[0], updated_at=META[1]))
            result = dict(total_count=len(rows), secrets=rows)
        elif path == f"{ROOT}/issues/{INTAKE}":
            result = self.issue(INTAKE, id=IID, comments=len(self.comments))
        elif path == f"{ROOT}/issues/{INTAKE}/comments":
            result = self.comments[(page-1)*100:page*100]
        elif path.startswith(f"{ROOT}/issues/comments/"):
            ident = int(path.rsplit("/", 1)[-1])
            result = next((comment for comment in self.comments if comment["id"] == ident), None)
            if result is None:
                raise ctl.Stop("API_NOT_FOUND")
        elif path == f"{ROOT}/actions/workflows/{ctl.WORKFLOW}/runs":
            status = query["status"][0]
            result = dict(total_count=int(status in self.active),
                          workflow_runs=[dict(id=1)] if status in self.active else [])
        elif path.startswith(ROOT+"/issues/"):
            result = self.targets[int(path.rsplit("/",1)[-1])]
        elif path.startswith(ROOT+"/pulls/"):
            result = self.targets[int(path.rsplit("/",1)[-1])]
        else:
            raise AssertionError("Unexpected fake GET: "+endpoint)
        return deepcopy(result)

    def set_grant(self, grant):
        self.write_log.append(("grant", deepcopy(grant)))
        previous = self.metadata
        self.metadata = [previous[0] if previous else ctl.stamp(self.clock()),
                         ctl.stamp(self.clock())]
        if self.set_hook:
            self.set_hook()

    def post_approval(self, number, body):
        assert number == INTAKE
        self.write_log.append(("post", body))
        value = approval(1000+len(self.comments), self.comments[0], body=body)
        value["created_at"] = value["updated_at"] = ctl.stamp(self.clock())
        self.comments.append(value)
        if self.post_hook:
            self.post_hook()
        return deepcopy(value)


class ApprovalPreviewTests(unittest.TestCase):
    def parsed(self, fields, *, ident=101):
        raw = request(ident)
        raw["body"] = REQUEST_PREFIX + json.dumps(fields, separators=(",", ":"))
        return ctl.parse_request(raw, ctl.IngressConfig(ctl.REPO_ID, INTAKE, IID), NOW)

    def test_r4_all_ingress_event_plans_match_actual_executor_fake_mutations(self):
        from tools.project_api import ProjectAPI, load_config
        from tools.project_request_ingress import REQUEST_EVENTS
        from tools.project_update import execute
        from test_project_api import FakeGitHub, content

        cfg = load_config()
        # Entries: event, expected (status/category/action/next_step),
        # optionally requested next step / resolved action, planned fields.
        # An absent planned key must be "維持", not clear, even if expected blank.
        cases = [
            ("working", ("todo", "theme", "clear", "clear"), None, None,
             {"status": "in_progress"}),
            ("working", ("todo", "task", "clear", "clear"), "working", None,
             {"status": "in_progress", "next_step": "working"}),
            ("working", ("todo", "theme", "review", "review"), None, None,
             {"status": "in_progress"}),
            ("review", ("todo", "task", "clear", "working"), "review", None,
             {"status": "in_progress", "action": "review", "next_step": "review"}),
            ("verification", ("in_progress", "theme", "review", "review"),
             "verification", "review",
             {"status": "in_progress", "action": "verification", "next_step": "verification"}),
            ("decision", ("todo", "clear", "decision", "decision"), "decision", None,
             {"status": "in_progress", "action": "decision", "next_step": "decision"}),
            ("resume", ("in_progress", "task", "review", "review"), "resume", "review",
             {"status": "in_progress", "action": "clear", "next_step": "resume"}),
            ("resume", ("in_progress", "theme", "review", "review"), None, "review",
             {"status": "in_progress", "action": "clear"}),
            ("resume", ("todo", "theme", "clear", "working"), None, None,
             {"status": "in_progress"}),
            ("complete", ("in_progress", "task", "review", "review"), None, "review",
             {"status": "done", "action": "clear", "next_step": "clear"}),
            ("complete", ("in_progress", "theme", "clear", "working"), "clear", None,
             {"status": "done", "action": "clear", "next_step": "clear"}),
            ("complete", ("done", "theme", "clear", "clear"), None, None,
             {"status": "done", "action": "clear", "next_step": "clear"}),
        ]
        self.assertEqual(set(REQUEST_EVENTS), {case[0] for case in cases})
        keys = ("status", "category", "action", "next_step")

        def option_name(key, code):
            if code == "clear":
                return "（空欄）"
            if key == "next_step":
                return cfg.next_steps[code]
            return cfg.fields[key]["options"][code]

        def fake_value(key, code):
            if code == "clear":
                return None
            return cfg.next_steps[code] if key == "next_step" else f"{key}_{code}"

        for event, expectations, next_code, resolved, plan in cases:
            for apply in (False, True):
                with self.subTest(event=event, expectations=expectations,
                                  next_code=next_code, resolved=resolved, apply=apply):
                    before = dict(zip(keys, expectations))
                    fields = dict(repository="dj-kata/sdvx_helper", number=7,
                                  kind="issue", event=event, apply=apply,
                                  expected_revision=REV, expected_status=before["status"],
                                  expected_category=before["category"], expected_action=before["action"],
                                  expected_next_step_code=before["next_step"])
                    if next_code is not None:
                        fields["next_step_code"] = next_code
                    if resolved is not None:
                        fields["resolved_action"] = resolved
                    envelope = self.parsed(fields)
                    preview = ctl.display_candidate(envelope, 86400)
                    fake = FakeGitHub()
                    fake.raw_content = content(
                        state="CLOSED" if event == "complete" else "OPEN",
                        reason="COMPLETED" if event == "complete" else None,
                        revision=REV)
                    fake.registered = True
                    fake.values.update({k: fake_value(k, code) for k, code in before.items()})
                    fake.values["target"] = "target_now"
                    start = deepcopy(fake.values)

                    for key in keys:
                        if key not in plan:
                            after = "（維持）"
                        elif plan[key] == "clear":
                            after = "（空欄にする）"
                        else:
                            after = option_name(key, plan[key])
                        self.assertEqual(preview.splitlines()[6 + keys.index(key)].strip(),
                                         f"{cfg.fields[key]['name']}: {option_name(key, before[key])} → {after}")

                    result = execute(ProjectAPI(fake), envelope.request)
                    planned_values = {k: fake_value(k, code) for k, code in plan.items()}
                    changed = {k: v for k, v in planned_values.items() if start[k] != v}
                    if apply:
                        self.assertEqual(dict(fake.writes), changed)
                        self.assertEqual(result.mutation_count, len(changed))
                        self.assertEqual(fake.values, {**start, **planned_values})
                    else:
                        self.assertFalse(fake.writes)
                        self.assertEqual(fake.values, start)
                        self.assertIn("ドライラン（DRY RUN：Projectを書き換えない）", preview)

    def test_r4_pr_labels_and_expiry_from_actual_ingress_ttl(self):
        raw = request(kind="pr", reported_agent="codex", apply=False)
        cfg = ctl.IngressConfig(ctl.REPO_ID, INTAKE, IID, ttl_seconds=1800)
        e = ctl.parse_request(raw, cfg, NOW)
        output = ctl.display_candidate(e, cfg.ttl_seconds)
        for expected in (
            f"{REPO} #51（PR）", "指摘後の作業再開", "報告元（自己申告）: codex",
            "期待値 → 更新予定（Private Projectの現在値ではありません）",
            "要求ID (request=101)", f"revision: {REV}", f"digest: {e.digest}",
            f"要求期限: {ctl.stamp(e.created_at+timedelta(seconds=1800))}",
            "残り60秒以下は承認不可", "ドライラン", "解消申告された本人の対応: レビュー",
        ):
            self.assertIn(expected, output)
        self.assertNotIn("実更新（APPLY）", output)


class OwnerControllerTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name)/"owner"
        self.store = ctl.StateStore(self.path)
        self.clock = Clock()
        self.gh = FakeGh(self.clock)
        self.gateway = ctl.Gateway(self.gh)
        self.out = []

    def run_cli(self, action, replies=(), *, ask=None, store=None):
        iterator = iter(replies)
        owner = ctl.Controller(self.gateway, store or self.store, clock=self.clock,
            ask=ask or (lambda _: next(iterator)), output=self.out.append)
        return owner.run(action)

    def init(self):
        self.assertEqual(self.run_cli("initialize", ["INITIALIZE"]), "INITIALIZED")
        self.assertEqual(self.gh.write_log, [])

    def state(self):
        with self.store.lock():
            return self.store.load()

    def approve(self):
        return self.run_cli("approve", ["APPROVE"])

    def resolve(self, choice="1", phrase="TERMINAL"):
        return self.run_cli("resolve", [choice, phrase])

    def test_manual_grant_migration_no_implicit_init_or_write(self):
        with self.assertRaisesRegex(ctl.Stop,"INITIALIZATION_REQUIRED"):
            self.run_cli("approve")
        self.assertEqual(self.run_cli("initialize", ["no"]), "CANCELLED")
        self.assertIsNone(self.state())
        self.init()
        self.assertEqual(self.state()["baseline"], META)
        with self.assertRaisesRegex(ctl.Stop,"STATE_ALREADY_EXISTS"):
            self.run_cli("initialize")
        self.assertEqual(self.gh.write_log, [])

    def test_approval_exact_current_p9_body_and_grant_then_hold(self):
        import hashlib
        self.init()
        self.assertEqual(self.run_cli("approve", [""]), "CANCELLED")
        self.assertEqual(self.gh.write_log, [])
        self.assertEqual(self.approve(), "POSTED_PENDING")
        self.assertEqual([x[0] for x in self.gh.write_log], ["grant","post"])
        grant = self.gh.write_log[0][1]
        digest = hashlib.sha256(self.gh.comments[0]["body"].encode()).hexdigest()
        self.assertEqual(grant["approvals"], [dict(request_id=101,digest=digest,decision="approve")])
        # Existing worker policy accepts the synthetic grant, not a new auth path.
        from tools.project_request_worker import IndividualPolicy
        policy = IndividualPolicy.parse(json.dumps(grant))
        self.assertGreater(policy.expires_at, self.clock())
        body = self.gh.write_log[1][1]
        self.assertEqual(json.loads(body[len(APPROVAL_PREFIX):]),dict(request_id=101,digest=digest))
        self.assertEqual(self.state()["pending"]["stage"], "posted")
        self.assertEqual(self.state()["pending"]["digest"], digest)
        self.assertIn("レビュー合格・マージ承認を意味しません", "\n".join(self.out))
        with self.assertRaisesRegex(ctl.Stop,"PENDING_GRANT_BLOCKS_APPROVAL"):
            self.run_cli("approve", store=ctl.StateStore(self.path))
        self.assertEqual(len(self.gh.write_log),2)

    def test_r4_complete_preview_and_explicit_clear_then_approval(self):
        # Review repro: even without next_step_code, completion clears guidance.
        # Exercise the real owner interaction and unchanged approval path.
        for explicit in (False, True):
            with self.subTest(explicit=explicit):
                # Each case has an independent owner journal and fake server.
                self.store = ctl.StateStore(self.path / str(explicit))
                self.gh = FakeGh(self.clock)
                self.gateway = ctl.Gateway(self.gh)
                self.out.clear()
                self.init()
                self.gh.targets[51].update(state="closed", state_reason="completed")
                raw = request(event="complete")
                fields = json.loads(raw["body"][len(REQUEST_PREFIX):])
                if explicit:
                    fields["next_step_code"] = "clear"
                else:
                    fields.pop("next_step_code")
                raw["body"] = REQUEST_PREFIX + json.dumps(fields, separators=(",", ":"))
                self.gh.comments = [raw]
                self.assertEqual(self.run_cli("approve", [""]), "CANCELLED")
                self.assertFalse(self.gh.write_log)
                self.out.clear()
                self.assertEqual(self.approve(), "POSTED_PENDING")
                self.assertEqual([x[0] for x in self.gh.write_log], ["grant", "post"])
                self.assertIn(
                    "次の一手: 変更内容と検証結果をレビューする → （空欄にする）",
                    "\n".join(self.out))

    def test_r4_untrusted_strings_never_appear_and_dry_run_is_manual(self):
        self.init()
        sentinel = "\x1b[2J arbitrary public text"
        valid = request(apply=False)
        valid["user"]["name"] = sentinel
        self.gh.targets[51].update(title=sentinel, body=sentinel)
        invalid = [request(ident=200+i, **{field: sentinel}) for i, field in enumerate((
            "repository", "event", "reported_agent", "expected_action",
            "expected_status", "expected_category", "expected_next_step_code",
            "expected_revision", "next_step_code", "resolved_action"))]
        invalid.append(request(ident=250, title=sentinel))
        self.gh.comments = [valid, *invalid]
        self.assertEqual(self.run_cli("approve", [""]), "CANCELLED")
        self.assertEqual(self.gh.write_log, [])
        output = "\n".join(self.out)
        self.assertNotIn(sentinel, output)
        self.assertIn("ドライラン（DRY RUN：Projectを書き換えない）", output)
        self.assertIn("報告元（自己申告）: dot", output)
        self.assertNotIn("request=200", output)
        self.assertEqual(self.approve(), "POSTED_PENDING")
        self.assertEqual([x[0] for x in self.gh.write_log], ["grant", "post"])

    def test_no_automatic_release_even_expired_and_status_read_only(self):
        self.init()
        self.approve()
        self.clock.now += timedelta(hours=1)
        calls = list(self.gh.calls)
        self.assertEqual(self.run_cli("status"),"PENDING")
        self.assertEqual(self.gh.calls,calls)
        with self.assertRaisesRegex(ctl.Stop,"PENDING_GRANT_BLOCKS_APPROVAL"):
            self.run_cli("approve", store=ctl.StateStore(self.path))
        self.assertEqual(len(self.gh.write_log),2)

    def test_owner_resolution_blocks_while_active_or_when_cancelled(self):
        self.init()
        self.approve()
        for status in ctl.ACTIVE_STATUSES:
            self.gh.active = {status}
            with self.subTest(status=status), self.assertRaisesRegex(ctl.Stop,"WORKFLOW_ACTIVE"):
                self.resolve()
        self.gh.active.clear()
        self.assertEqual(self.resolve(phrase=""),"CANCELLED")
        self.assertIsNotNone(self.state()["pending"])
        self.assertEqual(self.resolve(),"RESOLVED")
        self.assertEqual(self.state()["attempted"][0]["id"],101)
        self.assertIsNone(self.state()["pending"])
        self.assertEqual(len(self.gh.write_log),2)
        # Same ID cannot be approved even if its former approval is deleted.
        self.gh.comments.pop()
        self.clock.now += timedelta(seconds=2)
        self.assertEqual(self.run_cli("approve"),"NO_CANDIDATE")
        # A distinct request ID of identical body remains distinct; still needs confirm.
        self.gh.comments.append(request(102))
        self.assertEqual(self.run_cli("approve", [""]),"CANCELLED")
        self.assertEqual(self.run_cli("approve", ["APPROVE"]), "POSTED_PENDING")
        self.assertEqual(self.gh.write_log[-2][1]["approvals"][0]["request_id"],102)

    def test_set_response_unknown_blocks_fresh_runner_and_disposition(self):
        self.init()
        self.gh.set_hook = Mock(side_effect=ctl.Stop("FAKE_LOST_RESPONSE"))
        with self.assertRaisesRegex(ctl.Stop,"^SECRET_SET_UNCERTAIN$"):
            self.approve()
        self.assertEqual(self.state()["pending"]["stage"],"reserved")
        self.assertEqual(len(self.gh.write_log),1)
        with self.assertRaisesRegex(ctl.Stop,"PENDING_GRANT_BLOCKS_APPROVAL"):
            self.run_cli("approve", store=ctl.StateStore(self.path))
        with self.assertRaisesRegex(ctl.Stop,"OLD_GRANT_MAY_STILL_BE_ACTIVE"):
            self.resolve("2","HANDLED")
        self.clock.now += timedelta(minutes=11)
        self.assertEqual(self.resolve("2","HANDLED"),"RESOLVED")
        self.assertEqual(self.state()["attempted"][0]["disposition"],"handled")
        self.assertEqual(len(self.gh.write_log),1)

    def test_post_response_loss_never_posts_again(self):
        self.init()
        self.gh.post_hook = Mock(side_effect=ctl.Stop("FAKE_POST_RESPONSE_LOST"))
        with self.assertRaisesRegex(ctl.Stop,"^APPROVAL_POST_UNCERTAIN_RESPONSE$"):
            self.approve()
        self.assertEqual(self.state()["pending"]["stage"],"secret_written")
        self.assertEqual(len(self.gh.comments),2)
        with self.assertRaisesRegex(ctl.Stop,"PENDING_GRANT_BLOCKS_APPROVAL"):
            self.run_cli("approve", store=ctl.StateStore(self.path))
        self.assertEqual([x[0] for x in self.gh.write_log],["grant","post"])
        self.gh.metadata = None  # synthetic owner revocation after review
        # Global switch can be off while owner records disposition.
        self.gh.vars["PROJECT_REQUESTS_ENABLED"]="false"
        self.assertEqual(self.resolve("2","HANDLED"),"RESOLVED")
        self.assertEqual(len(self.gh.write_log),2)

    def readback_clock(self, *, advance_utc=True):
        """Synthetic time only; tests never sleep, never call actual gh."""
        self.elapsed = 0.0
        self.sleeps = []

        def sleep(delay):
            self.sleeps.append(delay)
            self.elapsed += delay
            if advance_utc:
                self.clock.now += timedelta(seconds=delay)

        self.gateway = ctl.Gateway(self.gh, sleep=sleep, monotonic=lambda: self.elapsed)

    def assert_post_unknown(self, code):
        with self.assertRaisesRegex(ctl.Stop, f"^{code}$"):
            self.approve()
        pending = self.state()["pending"]
        self.assertEqual(pending["stage"], "secret_written")
        self.assertIsNone(pending["approval_id"])
        self.assertEqual([x[0] for x in self.gh.write_log], ["grant", "post"])
        with self.assertRaisesRegex(ctl.Stop, "PENDING_GRANT_BLOCKS_APPROVAL"):
            self.run_cli("approve", store=ctl.StateStore(self.store.directory))
        self.assertEqual([x[0] for x in self.gh.write_log], ["grant", "post"])

    def test_post_readback_eventual_visibility_and_changing_count(self):
        self.init()
        self.readback_clock()
        get = self.gh.get
        lists = []
        timeouts = []

        def hook():
            def lag(path, *, timeout=45):
                timeouts.append(timeout)
                result = get(path)
                if path == f"{ROOT}/issues/{INTAKE}" and not lists:
                    result["comments"] -= 1
                if path == f"{ROOT}/issues/{INTAKE}" and len(lists) == 1:
                    result["comments"] -= 1  # first after-count also old
                if path.startswith(f"{ROOT}/issues/{INTAKE}/comments?"):
                    lists.append(path)
                    # First attempt stable old view, second inconsistent count,
                    # third complete snapshot. Only GETs may be repeated.
                    if len(lists) <= 2:
                        result = result[:-1]
                return result
            self.gh.get = lag

        self.gh.post_hook = hook
        self.assertEqual(self.approve(), "POSTED_PENDING")
        self.assertEqual(self.state()["pending"]["stage"], "posted")
        self.assertEqual(self.state()["pending"]["approval_id"], self.gh.comments[-1]["id"])
        self.assertEqual([x[0] for x in self.gh.write_log], ["grant", "post"])
        self.assertEqual(len(lists), 3)
        self.assertEqual(self.sleeps, [0.5, 1.0])
        self.assertTrue(all(0 < t <= ctl.POST_CONFIRM_SECONDS for t in timeouts))

    def test_post_readback_one_second_future_uses_actual_clock(self):
        self.init()
        self.readback_clock()
        future = NOW + timedelta(seconds=1)

        def hook():
            self.gh.comments[-1]["created_at"] = self.gh.comments[-1]["updated_at"] = ctl.stamp(future)

        self.gh.post_hook = hook
        self.assertEqual(self.approve(), "POSTED_PENDING")
        self.assertEqual(self.sleeps, [0.5, 1.0])
        self.assertGreaterEqual(self.clock(), future)
        self.assertEqual([x[0] for x in self.gh.write_log], ["grant", "post"])
        self.assertEqual(self.state()["pending"]["stage"], "posted")

    def test_post_readback_direct_get_404_transient_then_success(self):
        for sequence in (("API_NOT_FOUND",), ("API_TRANSIENT",),
                         ("API_NOT_FOUND", "API_TRANSIENT", "API_NOT_FOUND")):
            with self.subTest(sequence=sequence):
                self.clock.now = NOW
                self.store = ctl.StateStore(self.path / "-".join(sequence))
                self.gh = FakeGh(self.clock)
                self.gateway = ctl.Gateway(self.gh)
                self.init()
                self.readback_clock()
                get = self.gh.get
                remaining = list(sequence)
                paths = []

                def hook():
                    def delayed(path, *, timeout=45):
                        paths.append(path)
                        if path.startswith(f"{ROOT}/issues/comments/") and remaining:
                            raise ctl.Stop(remaining.pop(0))
                        return get(path)
                    self.gh.get = delayed

                self.gh.post_hook = hook
                self.assertEqual(self.approve(), "POSTED_PENDING")
                self.assertEqual(len(paths), len(sequence)+4)  # direct + one full page + two count GETs
                self.assertEqual(self.sleeps, list(ctl.POST_CONFIRM_DELAYS[1:len(sequence)+1]))
                self.assertEqual([x[0] for x in self.gh.write_log], ["grant", "post"])

    def test_post_readback_three_seconds_ahead_not_treated_as_authorized_early(self):
        self.init()
        self.readback_clock()
        future = NOW+timedelta(seconds=3)
        def hook():
            self.gh.comments[-1]["created_at"] = self.gh.comments[-1]["updated_at"] = ctl.stamp(future)
        self.gh.post_hook = hook
        self.assertEqual(self.approve(), "POSTED_PENDING")
        self.assertEqual(self.sleeps, [0.5, 1.0, 2.0])
        self.assertGreaterEqual(self.clock(), future)

    def test_post_readback_grant_expires_during_retry_even_if_post_was_timely(self):
        self.init()
        self.readback_clock()
        get = self.gh.get
        sleep = self.gateway.sleep

        def hook():
            self.clock.now = NOW+timedelta(minutes=9, seconds=59)
            def lag(path, *, timeout=45):
                raise ctl.Stop("API_NOT_FOUND")
            self.gh.get = lag

        def delay(seconds):
            sleep(seconds)
            self.clock.now += timedelta(seconds=1)

        self.gateway.sleep = delay
        self.gh.post_hook = hook
        self.assert_post_unknown("APPROVAL_POST_UNCERTAIN_EXPIRED")
        self.assertEqual(self.sleeps, [0.5])

    def test_post_readback_rate_limit_never_retries(self):
        self.init()
        self.readback_clock()
        self.gh.post_hook = lambda: setattr(self.gh, "get", Mock(side_effect=ctl.Stop("API_RATE_LIMIT")))
        self.assert_post_unknown("APPROVAL_POST_UNCERTAIN_RATE_LIMIT")
        self.assertEqual(self.gh.get.call_count, 1)
        self.assertEqual(self.sleeps, [])

    def test_post_readback_future_never_catches_up_stays_unknown(self):
        self.init()
        self.readback_clock(advance_utc=False)
        future = NOW + timedelta(seconds=1)
        def hook():
            self.gh.comments[-1]["created_at"] = self.gh.comments[-1]["updated_at"] = ctl.stamp(future)
        self.gh.post_hook = hook
        self.assert_post_unknown("APPROVAL_POST_UNCERTAIN_TIMESTAMP")
        self.assertEqual(self.sleeps, [0.5, 1.0, 2.0])
        self.assertEqual(self.clock(), NOW)

    def test_post_readback_metadata_changes_during_wait_never_accepted(self):
        self.init()
        self.readback_clock()
        sleep = self.gateway.sleep

        def future():
            created = ctl.stamp(NOW + timedelta(seconds=1))
            self.gh.comments[-1]["created_at"] = self.gh.comments[-1]["updated_at"] = created

        def edit_after_wait(delay):
            sleep(delay)
            self.gh.comments[-1]["updated_at"] = ctl.stamp(NOW + timedelta(seconds=2))

        self.gateway.sleep = edit_after_wait
        self.gh.post_hook = future
        self.assert_post_unknown("APPROVAL_POST_UNCERTAIN_METADATA")
        self.assertEqual(self.sleeps, [0.5])

    def test_post_readback_get_cost_scales_by_pages_and_four_attempts(self):
        # N includes the returned approval. The prior immediate list-based
        # path was N//100 + 1 page(s) plus two intake GETs.
        for n, immediate, delayed in ((2, 4, 16), (10, 4, 16), (100, 5, 17),
                                      (500, 9, 33), (1000, 14, 53)):
            for lag in (False, True):
                with self.subTest(n=n, lag=lag):
                    self.clock.now = NOW
                    self.store = ctl.StateStore(self.path / f"{n}-{lag}")
                    self.gh = FakeGh(self.clock)
                    self.gateway = ctl.Gateway(self.gh)
                    self.init()
                    self.readback_clock()
                    self.gh.comments.extend({"id": 20000+i, "body": "unrelated synthetic"}
                                            for i in range(n-2))
                    get = self.gh.get
                    calls = []
                    starts = []

                    def hook():
                        def read(path, *, timeout=45):
                            calls.append(path)
                            result = get(path)
                            if path.startswith(f"{ROOT}/issues/comments/"):
                                starts.append(path)
                                return result
                            if lag and len(starts) <= 3:
                                if path == f"{ROOT}/issues/{INTAKE}":
                                    result["comments"] -= 1
                                elif path.startswith(f"{ROOT}/issues/{INTAKE}/comments?"):
                                    result = [c for c in result if c["id"] != self.gh.comments[-1]["id"]]
                            return result
                        self.gh.get = read

                    self.gh.post_hook = hook
                    self.assertEqual(self.approve(), "POSTED_PENDING")
                    self.assertEqual(len(calls), delayed if lag else immediate)
                    self.assertEqual(len(starts), 4 if lag else 1)
                    self.assertEqual(self.elapsed, 3.5 if lag else 0.0)
                    self.assertEqual([x[0] for x in self.gh.write_log], ["grant", "post"])

    def test_post_readback_missing_exhausts_budget_and_never_reposts(self):
        self.init()
        self.readback_clock()
        get = self.gh.get
        lists = []

        def hook():
            def absent(path, *, timeout=45):
                result = get(path)
                if path == f"{ROOT}/issues/{INTAKE}":
                    result["comments"] -= 1
                if path.startswith(f"{ROOT}/issues/{INTAKE}/comments?"):
                    lists.append(path)
                    result = result[:-1]
                return result
            self.gh.get = absent

        self.gh.post_hook = hook
        self.assert_post_unknown("APPROVAL_POST_UNCERTAIN_NOT_VISIBLE")
        self.assertEqual(len(lists), len(ctl.POST_CONFIRM_DELAYS))
        self.assertEqual(self.sleeps, [0.5, 1.0, 2.0])
        self.assertEqual(len(self.gh.comments), 2)

    def test_post_readback_contradictions_stop_before_retry(self):
        for kind in ("duplicate", "semantic_duplicate", "different_id", "changed_body"):
            with self.subTest(kind=kind):
                self.store = ctl.StateStore(self.path / kind)
                self.gh = FakeGh(self.clock)
                self.gateway = ctl.Gateway(self.gh)
                self.init()
                self.readback_clock()
                post = self.gh.post_approval

                def conflict(number, body):
                    response = post(number, body)
                    if kind == "duplicate":
                        self.gh.comments.append(approval(response["id"]+1, self.gh.comments[0], body))
                    elif kind == "semantic_duplicate":
                        self.gh.comments.append(approval(response["id"]+1, self.gh.comments[0],
                            APPROVAL_PREFIX+json.dumps(json.loads(body[len(APPROVAL_PREFIX):]), indent=2)))
                    elif kind == "different_id":
                        get = self.gh.get
                        def conflicting_list(path, *, timeout=45):
                            result = get(path)
                            if path.startswith(f"{ROOT}/issues/{INTAKE}/comments?"):
                                result[-1] = approval(response["id"]+1, self.gh.comments[0], body)
                            return result
                        self.gh.get = conflicting_list
                    else:
                        self.gh.comments[-1]["body"] += " "
                    return response

                self.gh.post_approval = conflict
                self.assert_post_unknown("APPROVAL_POST_UNCERTAIN_DUPLICATE" if kind in ("duplicate", "semantic_duplicate")
                                         else "APPROVAL_POST_UNCERTAIN_CONFLICT")
                self.assertEqual(self.sleeps, [])

    def test_post_response_missing_id_or_body_is_not_readback_authority(self):
        for kind in ("missing_id", "non_id", "missing_body", "wrong_body", "response_lost"):
            with self.subTest(kind=kind):
                self.store = ctl.StateStore(self.path / kind)
                self.gh = FakeGh(self.clock)
                self.gateway = ctl.Gateway(self.gh)
                self.init()
                self.readback_clock()
                post = self.gh.post_approval
                calls_at_post = []

                def incomplete(number, body):
                    response = post(number, body)
                    calls_at_post.extend(self.gh.calls)
                    if kind == "missing_id":
                        response.pop("id")
                    elif kind == "non_id":
                        response["id"] = True
                    elif kind == "missing_body":
                        response.pop("body")
                    elif kind == "wrong_body":
                        response["body"] = "UNTRUSTED_BODY"
                    else:
                        raise ctl.Stop("RAW_API_ERROR_MUST_NOT_ESCAPE")
                    return response

                self.gh.post_approval = incomplete
                self.assert_post_unknown("APPROVAL_POST_UNCERTAIN_RESPONSE")
                self.assertEqual(self.gh.calls, calls_at_post)
                self.assertEqual(self.sleeps, [])
                self.assertEqual(len(self.gh.comments), 2)

    def test_known_post_id_requires_durable_evidence_before_confirmation(self):
        self.init()
        calls_at_post = []
        self.gh.post_hook = lambda: calls_at_post.extend(self.gh.calls)
        with patch("tools.projectctl.diag.write_record", side_effect=OSError("private path")):
            self.assert_post_unknown("APPROVAL_POST_UNCERTAIN_EVIDENCE")
        self.assertEqual(self.gh.calls, calls_at_post)
        self.assertNotIn("private path", "\n".join(self.out))
        self.assertFalse((self.store.directory/"post-evidence.json").exists())

    def test_post_readback_unknown_transport_aborts_without_retry(self):
        self.init()
        self.readback_clock()
        self.gh.post_hook = lambda: setattr(self.gh, "get",
            Mock(side_effect=ctl.Stop("SENSITIVE_API_ERROR")))
        self.assert_post_unknown("APPROVAL_POST_UNCERTAIN_READBACK")
        self.assertEqual(self.gh.get.call_count, 1)
        self.assertEqual(self.sleeps, [])

    def test_post_readback_deadline_applies_to_all_list_reads(self):
        self.init()
        self.readback_clock()
        get = self.gh.get
        limits = []

        def hook():
            def slow(path, *, timeout=45):
                limits.append(timeout)
                value = get(path)
                self.elapsed += 8.0
                return value
            self.gh.get = slow

        self.gh.post_hook = hook
        self.assert_post_unknown("APPROVAL_POST_UNCERTAIN_TIMEOUT")
        self.assertEqual(limits, [20.0, 12.0, 4.0])
        self.assertEqual(self.sleeps, [])

    def test_post_readback_approval_timestamp_and_grant_window_are_strict(self):
        for kind, stamp, observed, code in (
            ("far_future", NOW+timedelta(seconds=10), NOW, "TIMESTAMP"),
            ("pre_request", NOW-timedelta(minutes=6), NOW, "CONFLICT"),
            ("pre_grant", NOW-timedelta(minutes=3), NOW, "WINDOW"),
            ("expiry_equal", NOW+timedelta(minutes=10), NOW+timedelta(minutes=10), "EXPIRED"),
            ("parser_ttl_expired", NOW, NOW+timedelta(days=1), "EXPIRED"),
        ):
            with self.subTest(kind=kind):
                self.clock.now = NOW
                self.store = ctl.StateStore(self.path / kind)
                self.gh = FakeGh(self.clock)
                self.gateway = ctl.Gateway(self.gh)
                self.init()
                self.readback_clock()

                def hook():
                    self.gh.comments[-1]["created_at"] = self.gh.comments[-1]["updated_at"] = ctl.stamp(stamp)
                    self.clock.now = observed

                self.gh.post_hook = hook
                self.assert_post_unknown("APPROVAL_POST_UNCERTAIN_"+code)
                self.assertEqual(self.sleeps, [])

    def test_post_abrupt_exit_before_or_after_response_evidence_then_restart(self):
        cwd=Path(__file__).resolve().parents[1]
        script = r"""
import os,sys
from pathlib import Path
sys.path.insert(0, str(Path.cwd()/"tests"))
from test_projectctl import FakeGh, Clock, ctl
clock=Clock()
gh=FakeGh(clock)
g=ctl.Gateway(gh)
replies=iter(["INITIALIZE", "APPROVE"])
owner=ctl.Controller(g, ctl.StateStore(Path(sys.argv[1])), clock=clock,
                     ask=lambda _: next(replies), output=lambda _: None)
owner.run("initialize")
if sys.argv[2] == "before":
    gh.post_hook=lambda: os._exit(19)
else:
    g.confirm_post=lambda *args: os._exit(20)
owner.run("approve")
"""
        for when, code in (("before", 19), ("after", 20)):
            with self.subTest(when=when):
                self.store = ctl.StateStore(self.path / when)
                result = subprocess.run([sys.executable, "-c", script,
                                         str(self.store.directory), when],
                                        cwd=cwd, capture_output=True, check=False, timeout=20)
                self.assertEqual(result.returncode, code, result.stderr.decode(errors="replace"))
                p = self.state()["pending"]
                self.assertEqual(p["stage"], "secret_written")
                self.assertIsNone(p["approval_id"])
                evidence = self.store.directory / "post-evidence.json"
                self.assertEqual(evidence.exists(), when == "after")
                if evidence.exists():
                    row = json.loads(evidence.read_text(encoding="utf-8"))
                    self.assertEqual(row["request_id"], p["request_id"])
                    self.assertEqual(row["digest"], p["digest"])
                    self.assertEqual(row["expires_at"], p["expires_at"])
                    self.assertEqual(row["approval_id"], 1001)
                    self.assertEqual(set(row), {"version", "request_id", "digest", "expires_at",
                                                "approval_id", "recorded_at"})
                self.out.clear()
                self.assertEqual(self.run_cli("status"), "PENDING")
                self.assertEqual("POST応答ID（未検証）" in "\n".join(self.out), when == "after")
                with self.assertRaisesRegex(ctl.Stop,"PENDING_GRANT_BLOCKS_APPROVAL"):
                    self.run_cli("approve")
                self.assertEqual(self.gh.write_log, [])
                self.assertEqual(self.gh.calls, [])
                self.assertEqual(self.state()["pending"], p)

    def test_diagnostic_sidecar_private_fixed_and_journal_immutable_on_status(self):
        self.init()
        self.readback_clock()
        sentinel = "NEVER_DISPLAY_PRIVATE_RESPONSE_"+"123"
        self.gh.post_hook = Mock(side_effect=ctl.Stop(sentinel))
        with self.assertRaisesRegex(ctl.Stop,"^APPROVAL_POST_UNCERTAIN_RESPONSE$"):
            self.approve()
        record = self.store.directory / "last-diagnostic.json"
        data = json.loads(record.read_text(encoding="utf-8"))
        self.assertEqual(data, dict(version=1, code="APPROVAL_POST_UNCERTAIN_RESPONSE",
                                    phase="post", at=ctl.stamp(NOW)))
        if sys.platform != "win32":
            self.assertEqual(record.stat().st_mode & 0o077, 0)
        p = self.store.path.read_bytes()
        calls = list(self.gh.calls)
        self.out.clear()
        self.assertEqual(self.run_cli("status"), "PENDING")
        output = "\n".join(self.out)
        self.assertIn("承認POSTの応答が不明", output)
        self.assertIn("2026-12-28 08:10:00 UTC / 2026-12-28 17:10:00 JST", output)
        self.assertIn("期限まで約10分0秒", output)
        self.assertIn("成功確認の代用ではありません", output)
        self.assertNotIn(sentinel, output)
        self.assertEqual(record.read_text(encoding="utf-8").find(sentinel), -1)
        self.assertEqual(self.gh.calls, calls)
        self.assertEqual(self.store.path.read_bytes(), p)
        # Corrupt diagnostics not authoritative; no arbitrary code output,
        # no journal migration/overwrite, no false posted state.
        record.write_text(json.dumps({"version":1, "code":sentinel,
                                     "phase":"post", "at":ctl.stamp(NOW)}), encoding="utf-8")
        self.out.clear()
        self.assertEqual(self.run_cli("status"), "PENDING")
        self.assertIn("ローカル停止記録を確認できません", "\n".join(self.out))
        self.assertNotIn(sentinel, "\n".join(self.out))
        self.assertEqual(self.store.path.read_bytes(), p)
        self.assertEqual(self.gh.calls, calls)

    def test_diagnostic_before_secret_and_unknown_metadata_conditions(self):
        for kind in ("before", "secret", "metadata"):
            with self.subTest(kind=kind):
                self.store = ctl.StateStore(self.path / kind)
                self.gh = FakeGh(self.clock)
                self.gateway = ctl.Gateway(self.gh)
                self.init()
                if kind == "before":
                    self.gh.active.add("queued")
                    code, phase, writes = "WORKFLOW_ACTIVE_RECHECK", "before_secret", []
                elif kind == "secret":
                    self.gh.set_hook = Mock(side_effect=ctl.Stop("untrusted"))
                    code, phase, writes = "SECRET_SET_UNCERTAIN", "secret_setting", ["grant"]
                else:
                    self.gh.set_hook = lambda: setattr(self.gh, "metadata", deepcopy(META))
                    code, phase, writes = "SECRET_WRITE_UNVERIFIED", "secret_setting", ["grant"]
                with self.assertRaisesRegex(ctl.Stop, f"^{code}$"):
                    self.approve()
                data = json.loads((self.store.directory/"last-diagnostic.json").read_text(encoding="utf-8"))
                self.assertEqual((data["code"],data["phase"]), (code,phase))
                self.assertEqual([x[0] for x in self.gh.write_log], writes)
                self.assertNotIn("untrusted", "\n".join(self.out))

    def test_old_v1_journal_no_sidecars_remains_ready_and_unchanged(self):
        self.init()
        data = self.store.path.read_bytes()
        self.assertEqual(json.loads(data)["version"], 1)
        self.assertFalse((self.store.directory/"post-evidence.json").exists())
        self.assertFalse((self.store.directory/"last-diagnostic.json").exists())
        calls = list(self.gh.calls)
        self.assertEqual(self.run_cli("status"), "READY")
        self.assertEqual(self.store.path.read_bytes(), data)
        self.assertEqual(self.gh.calls, calls)

    def test_same_second_or_unverified_secret_metadata_no_comment(self):
        self.init()
        self.gh.set_hook = lambda: setattr(self.gh,"metadata",deepcopy(META))
        with self.assertRaisesRegex(ctl.Stop,"SECRET_WRITE_UNVERIFIED"):
            self.approve()
        self.assertEqual([x[0] for x in self.gh.write_log],["grant"])
        self.assertEqual(self.state()["pending"]["stage"],"reserved")

    def test_public_mutations_during_confirmation_no_writes(self):
        changes = (
            lambda: self.gh.targets[51].update(updated_at=ctl.stamp(NOW)),
            lambda: self.gh.comments[0].update(body=self.gh.comments[0]["body"]+" "),
            lambda: setattr(self.gh,"main","b"*40),
            lambda: self.gh.comments.append(request(102)),
            lambda: self.gh.vars.update(PROJECT_REQUESTS_APPLY_ENABLED="false"),
            lambda: setattr(self.gh,"metadata",None),
            lambda: self.gh.active.add("queued"),
        )
        for change in changes:
            with self.subTest(change=change):
                self.gh = FakeGh(self.clock)
                self.gateway = ctl.Gateway(self.gh)
                # Independent ready state, no reuse of mutated fake data.
                self.store = ctl.StateStore(Path(self.dir.name)/str(changes.index(change)))
                self.init()
                def ask(_):
                    change()
                    return "APPROVE"
                with self.assertRaises(ctl.Stop):
                    self.run_cli("approve", ask=ask)
                self.assertEqual(self.gh.write_log,[])
                self.assertIsNone(self.state()["pending"])

    def test_change_after_grant_stops_before_post_and_preserves_hold(self):
        self.init()
        self.gh.set_hook=lambda: self.gh.targets[51].update(updated_at=ctl.stamp(NOW))
        with self.assertRaisesRegex(ctl.Stop,"REQUEST_CHANGED_OR_CONFLICT"):
            self.approve()
        self.assertEqual([x[0] for x in self.gh.write_log],["grant"])
        self.assertEqual(self.state()["pending"]["stage"],"secret_written")

    def test_scheduled_run_begins_after_grant_blocks_post(self):
        self.init()
        self.gh.set_hook=lambda: self.gh.active.add("in_progress")
        with self.assertRaisesRegex(ctl.Stop,"WORKFLOW_ACTIVE"):
            self.approve()
        self.assertEqual([x[0] for x in self.gh.write_log],["grant"])
        self.assertEqual(self.state()["pending"]["stage"],"secret_written")

    def test_cutoffs_expiry_edited_future_standing_approval_revision(self):
        self.init()
        self.gh.comments=[
            request(101, created=NOW-timedelta(hours=2)),  # not_before
            request(102, created=NOW-timedelta(minutes=40)), # apply cutoff
            request(103, created=NOW-timedelta(hours=25)),  # TTL
            request(104, created=NOW+timedelta(seconds=1)),
            request(105, authorization="standing"),
            request(106),
            request(107, expected_revision=ctl.stamp(NOW-timedelta(hours=3))),
            request(108),
            request(109),
        ]
        self.gh.comments[5]["updated_at"]=ctl.stamp(NOW)
        self.gh.comments += [approval(900,self.gh.comments[7]),
                             approval(901,self.gh.comments[8],body=APPROVAL_PREFIX+
                                      json.dumps(dict(request_id=109,digest="b"*64)))]
        self.assertEqual(self.run_cli("approve"),"NO_CANDIDATE")
        self.assertEqual(self.gh.write_log,[])
        # A preview before apply cutoff is still a valid individual dry run.
        self.gh.comments.append(request(110,created=NOW-timedelta(minutes=40),apply=False))
        self.assertEqual(self.run_cli("approve", [""]),"CANCELLED")
        self.assertIn("DRY RUN", "\n".join(self.out))

    def test_identical_body_distinct_ids_same_item_conflict_no_post(self):
        self.init()
        self.gh.comments.append(request(102))
        self.assertEqual(self.gh.comments[0]["body"], self.gh.comments[1]["body"])
        self.assertEqual(self.run_cli("approve"),"NO_CANDIDATE")
        self.assertEqual(self.gh.write_log,[])
        self.assertIn("request=101", "\n".join(self.out))
        self.assertIn("request=102", "\n".join(self.out))

    def test_multiple_different_items_require_selection_and_confirmation(self):
        self.init()
        self.gh.comments.append(request(102,number=52))
        self.assertEqual(self.run_cli("approve",[""]),"CANCELLED")
        self.assertEqual(self.run_cli("approve",["2",""]),"CANCELLED")
        self.assertEqual(self.gh.write_log,[])
        self.assertEqual(self.run_cli("approve",["2","APPROVE"]),"POSTED_PENDING")
        self.assertEqual(self.gh.write_log[0][1]["approvals"][0]["request_id"],102)

    def test_main_and_intake_and_owner_and_env_override(self):
        self.gh.owner_id=1
        with self.assertRaisesRegex(ctl.Stop,"OWNER_AUTH"):
            self.run_cli("initialize")
        self.gh.owner_id=ctl.OWNER_ID
        self.init()
        self.gh.env_vars["PROJECT_REQUESTS_NOT_BEFORE"]=self.gh.vars["PROJECT_REQUESTS_NOT_BEFORE"]
        with self.assertRaisesRegex(ctl.Stop,"ENVIRONMENT_VARIABLE_OVERRIDE"):
            self.run_cli("approve")
        self.assertEqual(self.gh.write_log,[])

    def test_completed_versus_not_planned(self):
        self.init()
        self.gh.comments=[request(event="complete",expected_action="clear",
                                  expected_next_step_code="resume",next_step_code="clear")]
        # Remove optional resolved_action rather than passing null.
        q=json.loads(self.gh.comments[0]["body"][len(REQUEST_PREFIX):])
        q.pop("resolved_action")
        self.gh.comments[0]["body"]=REQUEST_PREFIX+json.dumps(q)
        self.gh.targets[51].update(state="closed",state_reason="not_planned")
        self.assertEqual(self.run_cli("approve"),"NO_CANDIDATE")
        self.gh.targets[51]["state_reason"]="completed"
        self.assertEqual(self.run_cli("approve",[""]),"CANCELLED")
        self.assertEqual(self.gh.write_log,[])

    def test_app_authored_approval_response_is_not_verified(self):
        self.init()
        self.gh.post_hook=lambda: self.gh.comments[-1].update(performed_via_github_app={"id":APP_ID,"slug":APP_SLUG})
        with self.assertRaisesRegex(ctl.Stop,"APPROVAL_POST_UNCERTAIN"):
            self.approve()
        self.assertEqual(self.state()["pending"]["stage"],"secret_written")
        self.assertEqual(len(self.gh.write_log),2)

    def test_abrupt_process_exit_leaves_durable_pending(self):
        self.init()
        cwd=Path(__file__).resolve().parents[1]
        script=("""
from pathlib import Path
from tools.projectctl import StateStore
import os,sys
with StateStore(Path(sys.argv[1])).lock() as store:
    s=store.load()
    s["pending"]={"request_id":101,"digest":"a"*64,"stage":"reserved",
                  "approval_id":None,"after_meta":None,"expires_at":"2026-12-28T08:10:00Z"}
    store.save(s)
    os._exit(17)
""")
        result=subprocess.run([sys.executable,"-c",script,str(self.path)],cwd=cwd,
                              capture_output=True,check=False,timeout=15)
        self.assertEqual(result.returncode,17,result.stderr.decode())
        self.assertEqual(self.state()["pending"]["stage"],"reserved")
        with self.assertRaisesRegex(ctl.Stop,"PENDING_GRANT_BLOCKS_APPROVAL"):
            self.run_cli("approve",store=ctl.StateStore(self.path))
        self.assertEqual(self.gh.write_log,[])

    def test_boundary_values_and_preview(self):
        self.init()
        for created,apply,eligible in (
           (NOW-timedelta(hours=1),False,True),
           (NOW-timedelta(hours=1,seconds=1),False,False),
           (NOW-timedelta(minutes=30),True,True),
           (NOW-timedelta(minutes=30,seconds=1),True,False)):
            with self.subTest(created=created,apply=apply):
                self.gh.comments=[request(created=created,apply=apply)]
                self.assertEqual(self.run_cli("approve",[""]),"CANCELLED" if eligible else "NO_CANDIDATE")
        self.gh.vars["PROJECT_REQUESTS_NOT_BEFORE"]=ctl.stamp(NOW-timedelta(days=2))
        old_revision=ctl.stamp(NOW-timedelta(days=2))
        self.gh.targets[51]["updated_at"]=old_revision
        self.gh.comments=[request(created=NOW-timedelta(hours=24),apply=False,expected_revision=old_revision)]
        self.assertEqual(self.run_cli("approve"),"NO_CANDIDATE")
        self.gh.comments=[request(created=NOW-timedelta(hours=24)+timedelta(seconds=60),apply=False,expected_revision=old_revision)]
        self.assertEqual(self.run_cli("approve"),"NO_CANDIDATE")
        self.gh.comments=[request(created=NOW-timedelta(hours=24)+timedelta(seconds=61),apply=False,expected_revision=old_revision)]
        self.assertEqual(self.run_cli("approve",[""]),"CANCELLED")
        self.gh.targets[51]["updated_at"]=REV
        self.gh.vars["PROJECT_REQUESTS_APPLY_ENABLED"]="false"
        self.gh.comments=[request(apply=True)]
        self.assertEqual(self.run_cli("approve"),"NO_CANDIDATE")
        self.assertEqual(self.gh.write_log,[])

    def test_pr_updated_at_is_not_head_binding(self):
        self.init()
        self.gh.comments=[request(kind="pr")]
        self.gh.targets[51].update(url=f"{ctl.API}/{ROOT}/pulls/51",
            base={"repo":{"full_name":REPO}},head={"sha":"c"*40})
        self.assertEqual(self.run_cli("approve",[""]),"CANCELLED")
        self.gh.targets[51]["head"]["sha"]="d"*40
        # updated_at only, deliberately not stronger review result binding.
        self.assertEqual(self.run_cli("approve",[""]),"CANCELLED")
        self.gh.targets[51]["updated_at"]=ctl.stamp(NOW)
        self.assertEqual(self.run_cli("approve"),"NO_CANDIDATE")
        self.assertEqual(self.gh.write_log,[])

    def test_menu_default_single_candidate_no_request_id_copy(self):
        self.assertEqual(self.run_cli("menu",["INITIALIZE"]),"INITIALIZED")
        self.assertEqual(self.run_cli("menu",["APPROVE"]),"POSTED_PENDING")
        self.assertEqual(self.run_cli("menu",["1","TERMINAL"]),"RESOLVED")
        self.assertEqual([x[0] for x in self.gh.write_log],["grant","post"])

    def test_public_scan_is_not_terminal_and_metadata_change_fails(self):
        self.init()
        self.approve()
        self.gh.metadata=[META[0],ctl.stamp(NOW+timedelta(seconds=1))]
        with self.assertRaisesRegex(ctl.Stop,"TERMINAL_PATH_UNVERIFIED"):
            self.resolve()
        self.assertIsNotNone(self.state()["pending"])
        self.assertEqual(len(self.gh.write_log),2)

    def test_recovery_setting_never_mixes_with_approval(self):
        self.init()
        self.gh.recovery_present = True
        with self.assertRaisesRegex(ctl.Stop,"RECOVERY_CONFIGURATION_PRESENT"):
            self.run_cli("approve")
        self.assertEqual(self.gh.write_log,[])
        # Reappearance during confirmation is also refused before writing.
        self.gh.recovery_present = False
        def ask(_):
            self.gh.recovery_present = True
            return "APPROVE"
        with self.assertRaisesRegex(ctl.Stop,"RECOVERY_CONFIGURATION_PRESENT"):
            self.run_cli("approve",ask=ask)
        self.assertEqual(self.gh.write_log,[])

    def test_owner_approval_edited_expired_or_app_authored_not_candidate(self):
        self.init()
        req=self.gh.comments[0]
        for changes in (
                {"created_at":ctl.stamp(NOW-timedelta(days=2))},
                {"updated_at":ctl.stamp(NOW+timedelta(seconds=2))},
                {"performed_via_github_app":{"id":APP_ID,"slug":APP_SLUG}}):
            with self.subTest(changes=changes):
                other=approval(200,req)
                other.update(changes)
                self.gh.comments=[req,other]
                self.assertEqual(self.run_cli("approve"),"NO_CANDIDATE")
        self.assertEqual(self.gh.write_log,[])

    def test_cross_process_lock_and_corruption_fail_closed(self):
        self.init()
        cwd=Path(__file__).resolve().parents[1]
        child_code=("from pathlib import Path; from tools.projectctl import StateStore,Stop; "
                    "import sys; s=StateStore(Path(sys.argv[1])); "
                    "\ntry:\n with s.lock(): pass\nexcept Stop: sys.exit(3)\n")
        with self.store.lock():
            r=subprocess.run([sys.executable,"-c",child_code,str(self.path)],cwd=cwd,
                             capture_output=True,check=False,timeout=15)
            self.assertEqual(r.returncode,3,r.stderr.decode())
        self.store.path.write_text("{invalid",encoding="utf-8")
        with self.assertRaisesRegex(ctl.Stop,"STATE_INVALID"):
            self.run_cli("approve")
        self.assertEqual(self.gh.write_log,[])


class GhTransportTests(unittest.TestCase):
    def test_grant_stdin_only_fixed_repo_and_no_environment_tokens(self):
        runner=Mock(return_value=subprocess.CompletedProcess([],0,b"",b"SENSITIVE"))
        g=ctl.Gh("/usr/bin/gh","/isolated","/owner-auth",runner=runner,home="/owner")
        grant={"version":1,"not_before":"synthetic","secret_test":"NEVER_IN_ARGV"}
        g.set_grant(grant)
        args,kwargs=runner.call_args
        self.assertEqual(args[0],["/usr/bin/gh","secret","set",ctl.SECRET,"--env",ctl.ENVIRONMENT,
                                  "--repo","github.com/"+REPO])
        self.assertEqual(json.loads(kwargs["input"]),grant)
        self.assertNotIn("NEVER_IN_ARGV",repr(args))
        self.assertFalse(kwargs["shell"])
        self.assertEqual(set(kwargs["env"]).intersection({"GH_TOKEN","GITHUB_TOKEN","GH_DEBUG"}),set())
        self.assertEqual(kwargs["env"]["GH_CONFIG_DIR"],"/owner-auth")

    def test_shortcut_contract_and_windows_parser(self):
        import os
        path=Path(__file__).resolve().parents[1]/"tools"/"projectctl-shortcut.ps1"
        script=path.read_text(encoding="utf-8")
        self.assertIn("--exec /usr/bin/python3 -E -s -B",script)
        self.assertIn("projectctl.py",script)
        self.assertIn("no overwrite",script)
        self.assertIn("--hold-on-exit menu",script)
        self.assertIn("[IO.File]::Replace($temp, $link, $backup)",script)
        self.assertIn("Get-FileHash",script)
        self.assertIn("$old.Arguments -cne $oldArgs",script)
        self.assertNotIn("Set-ExecutionPolicy",script)
        self.assertNotIn("GH_TOKEN",script)
        if os.name == "nt":
            # Parse only; never instantiate COM or create a shortcut on CI.
            command="$e=$null; $t=$null; [System.Management.Automation.Language.Parser]::ParseFile($env:P12_TEST_PS1,[ref]$t,[ref]$e) | Out-Null; if($e.Count -ne 0){exit 1}"
            result=subprocess.run(["powershell.exe","-NoProfile","-NonInteractive",
                                   "-Command",command],env=os.environ|{"P12_TEST_PS1":str(path)},
                                  capture_output=True,check=False,timeout=20)
            self.assertEqual(result.returncode,0,result.stderr.decode(errors="replace"))

    def test_http_include_status_and_rate_limit_only_fixed_codes(self):
        for status, header, code in (
            (429, b"", "API_RATE_LIMIT"),
            (403, b"X-RateLimit-Remaining: 0\r\n", "API_RATE_LIMIT"),
            (403, b"Retry-After: 5\r\n", "API_RATE_LIMIT"),
            (403, b"X-RateLimit-Remaining: 1\r\n", "API_PERMISSION"),
            (404, b"", "API_NOT_FOUND"),
            (503, b"", "API_TRANSIENT"),
        ):
            with self.subTest(status=status,header=header):
                stdout=b"HTTP/2.0 "+str(status).encode()+b" Error\r\n"+header+b"\r\nRAW_SECRET_BODY"
                runner=Mock(return_value=subprocess.CompletedProcess([],1,stdout,b"RAW_SECRET_ERROR"))
                g=ctl.Gh("/usr/bin/gh","/isolated","/owner-auth",runner=runner,home="/owner")
                with self.assertRaisesRegex(ctl.Stop, f"^{code}$"):
                    g.get("user", timeout=0.5)
                runner.assert_called_once()
                self.assertIn("--include", runner.call_args.args[0])
                self.assertEqual(runner.call_args.kwargs["timeout"],0.5)
        runner=Mock(return_value=subprocess.CompletedProcess([],0,b"HTTP/2.0 200 OK\nContent-Type: application/json\n\n{\"id\":1}",b""))
        g=ctl.Gh("/usr/bin/gh","/isolated","/owner-auth",runner=runner,home="/owner")
        self.assertEqual(g.get("user"), {"id":1})
        runner.side_effect=subprocess.TimeoutExpired("gh",1)
        with self.assertRaisesRegex(ctl.Stop,"^API_TRANSIENT$"):
            g.get("user")
        with self.assertRaisesRegex(ctl.Stop,"^GH_FAILED_OR_UNCERTAIN$"):
            g.post_approval(INTAKE,APPROVAL_PREFIX+'{"request_id":1}')

    def test_shortcut_hold_all_exit_results_and_direct_cli_unchanged(self):
        for mode, result in (("POSTED_PENDING",0), ("NO_CANDIDATE",0),
                             ("CANCELLED",0), ("ERROR",1)):
            with self.subTest(mode=mode):
                entry=Mock(return_value=result)
                close=Mock(return_value="")
                with patch("sys.stdin.isatty", return_value=True), patch("sys.stdout.isatty", return_value=True):
                    self.assertEqual(ctl.main(["--hold-on-exit","menu"],entrypoint=entry, ask_close=close),result)
                    close.assert_called_once()
                    self.assertEqual(ctl.main(["menu"],entrypoint=entry,ask_close=close),result)
                    close.assert_called_once()
                with patch("sys.stdin.isatty", return_value=False):
                    self.assertEqual(ctl.main(["--hold-on-exit","menu"],entrypoint=entry,ask_close=close),result)
                    close.assert_called_once()
        close=Mock(side_effect=KeyboardInterrupt())
        with patch("sys.stdin.isatty",return_value=True),patch("sys.stdout.isatty",return_value=True):
            self.assertEqual(ctl.main(["--hold-on-exit","menu"],entrypoint=Mock(return_value=1),ask_close=close),1)

    def test_no_retry_or_raw_error_on_post_failure(self):
        runner=Mock(return_value=subprocess.CompletedProcess([],1,b"SECRET_RESPONSE",b"SECRET_ERROR"))
        g=ctl.Gh("/usr/bin/gh","/isolated","/owner-auth",runner=runner,home="/owner")
        with self.assertRaisesRegex(ctl.Stop,"^GH_FAILED_OR_UNCERTAIN$"):
            g.post_approval(INTAKE,APPROVAL_PREFIX+'{"request_id":1}')
        runner.assert_called_once()
        args,kwargs=runner.call_args
        self.assertIn("--method",args[0])
        self.assertIn("POST",args[0])
        self.assertEqual(json.loads(kwargs["input"])["body"],APPROVAL_PREFIX+'{"request_id":1}')
        with self.assertRaisesRegex(ctl.Stop,"GH_ENDPOINT_NOT_ALLOWED"):
            g.get("repos/other/private")
        runner.assert_called_once()


if __name__=="__main__":
    unittest.main()
