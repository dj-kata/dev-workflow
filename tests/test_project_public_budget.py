"""P19 shared parser, fences, cache and API accounting: synthetic HTTP only."""
from datetime import datetime, timedelta, timezone
from email.message import Message
from pathlib import Path
import io
import unittest
import urllib.error

from tools import project_public_budget_core as c
from tools import project_standing_plan as p
from tools import project_schedule_status as s
from tools.sync_public_budget import block
from test_project_standing_plan import NOW, END, REPO, OTHER, A, B, C, raw, identity, MemoryStore
import test_project_standing_plan as old_standing
import test_project_schedule_status as old_schedule


class Clock:
    def __init__(self):
        self.wall, self.mono = NOW, 0

    def now(self):
        return self.wall

    def monotonic(self):
        return self.mono

    def advance(self, seconds):
        self.wall += timedelta(seconds=seconds)
        self.mono += seconds


def headers(remaining=50, *, reset=NOW+timedelta(minutes=30), resource="core"):
    return {"X-RateLimit-Limit": "60", "X-RateLimit-Remaining": str(remaining),
            "X-RateLimit-Reset": str(int(reset.timestamp())), "X-RateLimit-Resource": resource}


class BudgetTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.budget = c.ApiBudget(now=self.clock.now, monotonic=self.clock.monotonic)

    def test_embedded_blocks_match_canonical(self):
        root = Path(__file__).resolve().parents[1]/"tools"
        expected = block((root/"project_public_budget_core.py").read_text(encoding="utf-8"))
        for name in ("project_standing_plan.py", "project_schedule_status.py"):
            self.assertEqual(block((root/name).read_text(encoding="utf-8")), expected)
        self.assertEqual(c.RATE_MARGIN, p.RATE_MARGIN)
        self.assertEqual(c.RATE_MARGIN, s.RATE_MARGIN)

    def test_required_boundary_and_last_valid_not_current(self):
        for left, outcome in [(0,"blocked"),(1,"short"),(6,"short"),(7,"low"),(11,"low"),(12,"ok")]:
            b = c.ApiBudget(now=self.clock.now, monotonic=self.clock.monotonic)
            b.observe(headers(left), 200)
            self.assertEqual(b.estimate(7), outcome)
        self.budget.observe(headers(10), 200)
        self.budget.observe({}, 200)
        rep=self.budget.report()
        self.assertIsNone(rep['recent_remaining'])
        self.assertEqual(rep['previous']['remaining'],10)
        self.assertEqual(rep['diagnostic'], 'QUOTA_UNKNOWN')
        self.assertEqual(self.budget.estimate(99), 'unknown')

    def test_staleness_reset_and_resource(self):
        self.budget.observe(headers(12),200)
        self.clock.advance(300)
        self.assertEqual(self.budget.recent_remaining(),12)
        self.clock.advance(1)
        self.assertEqual(self.budget.report()['diagnostic'],'QUOTA_STALE')
        self.budget.observe(headers(50, resource='search'),200)
        self.assertIsNone(self.budget.recent_remaining())
        self.budget.observe(headers(50, reset=self.clock.now()),200)
        self.assertEqual(self.budget.report()['diagnostic'],'QUOTA_STALE')
        self.budget.observe(headers(50),200)
        self.assertEqual(self.budget.recent_remaining(),50)

    def test_invalid_and_duplicate_headers(self):
        for field,value in [('X-RateLimit-Limit','0'),('X-RateLimit-Limit','-1'),('X-RateLimit-Remaining','61'),
                            ('X-RateLimit-Reset','999999999999'),('X-RateLimit-Resource','PRIVATE\nINJECT'),
                            ('Retry-After','PRIVATE'),('X-RateLimit-Remaining','1'*200)]:
            h=headers(); h[field]=value
            self.budget.observe(h,200)
            self.assertEqual(self.budget.report()['diagnostic'],'QUOTA_HEADER_INVALID')
            self.assertIsNone(self.budget.recent_remaining())
            self.assertNotIn('PRIVATE', str(self.budget.report()))
        dupe=Message()
        for k,v in headers().items(): dupe.add_header(k,v)
        dupe.add_header('x-ratelimit-remaining','0')
        self.budget.observe(dupe,200)
        self.assertEqual(self.budget.report()['diagnostic'],'QUOTA_HEADER_INVALID')

    def test_server_fence_monotonic_and_retry_after_both(self):
        h=headers(0,reset=NOW+timedelta(seconds=30));h['Retry-After']='60'
        self.budget.observe(h,429)
        self.clock.wall += timedelta(hours=1)  # wall cannot release fence
        self.assertTrue(self.budget.blocked())
        self.assertEqual(self.budget.report()['diagnostic'],'QUOTA_CLOCK_RECHECK')
        self.clock.advance(59)
        self.assertTrue(self.budget.blocked())
        self.clock.advance(1)
        self.assertFalse(self.budget.blocked())
        self.assertIsNone(self.budget.recent_remaining())
        self.budget.observe(headers(50,reset=self.clock.now()+timedelta(minutes=30)),200)
        self.assertEqual(self.budget.recent_remaining(),50)

    def test_secondary_unknown_60_seconds_and_no_shortening(self):
        self.budget.observe({},429)
        self.assertTrue(self.budget.blocked())
        self.clock.advance(40)
        # An unexpected later success/header may not shorten a server fence.
        self.budget.observe(headers(59),200)
        self.assertTrue(self.budget.blocked())
        self.clock.advance(20)
        self.assertFalse(self.budget.blocked())
        h=headers(12);h['Retry-After']='120'
        r=self.budget.observe(h,403)
        self.assertEqual(r.kind,'secondary_possible')
        self.clock.advance(119)
        self.assertTrue(self.budget.blocked())

    def test_clock_rollback_and_large_forward(self):
        self.budget.observe(headers(30),200)
        self.clock.wall -= timedelta(seconds=1)
        self.assertEqual(self.budget.report()['diagnostic'],'QUOTA_CLOCK_RECHECK')
        self.assertIsNone(self.budget.recent_remaining())
        self.budget.observe(headers(30),200)
        self.assertEqual(self.budget.recent_remaining(),30)
        self.clock.wall += timedelta(seconds=10)
        self.budget.observe(headers(30),200)
        self.assertEqual(self.budget.report()['diagnostic'],'QUOTA_CLOCK_RECHECK')


class DynamicOpener(old_standing.R11StructuredDiagnostics.HeaderOpener):
    def __init__(self, clock, left=None):
        super().__init__()
        self.clock, self.left = clock, left
        self.delay = 0
    def open(self, req, timeout):
        result = super().open(req, timeout)
        self.clock.advance(self.delay)
        if self.left is not None:
            self.left -= 1
            result.headers.update(headers(max(0,self.left), reset=self.clock.now()+timedelta(minutes=30)))
        return result


class P13CacheTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.op = DynamicOpener(self.clock)
        self.api = p.PublicMetadata(opener=self.op,now=self.clock.now,monotonic=self.clock.monotonic)
        self.output=[]
        self.menu = p.Menu(MemoryStore(), self.api, read=lambda _: '', write=self.output.append, now=self.clock.now)
        self.planner=self.menu.planner
        self.planner.new(END)

    def display(self):
        n=len(self.op.calls); self.output.clear(); self.menu.cached_list()
        self.assertEqual(len(self.op.calls),n)
        return '\n'.join(self.output)

    def test_add_display_zero_get_and_fresh_validation(self):
        keys=[A,B,C,(OTHER,2,'issue'),(OTHER,3,'pr'),C]
        self.assertEqual(self.planner.add(keys,('working',)),(5,1))
        self.assertEqual(len(self.op.calls),7)
        self.assertIn('前回 Open',self.display())
        self.planner.refresh(); self.assertEqual(len(self.op.calls),14)
        self.planner.validate_saving(); self.assertEqual(len(self.op.calls),21)
        self.display(); self.assertEqual(len(self.op.calls),21)
        # Existing independent P17 fixture accounts normal & detailed GETs.
        fake,_,_=old_schedule.ScheduleStatusTests().r9_fixture()
        quick=fake.report(None)['api_calls']
        fake,_,_=old_schedule.ScheduleStatusTests().r9_fixture()
        detail=fake.report(7)['api_calls']
        self.assertEqual((quick,detail),(17,25))
        self.assertEqual((21+quick+detail,14+quick+detail,14+detail),(63,56,39))

    def test_menu16_and_menu1_actual_counts(self):
        for menu_choice, expected in [('16',14),('1',21)]:
            with self.subTest(choice=menu_choice):
                self.setUp()
                keys=[A,B,C,(OTHER,2,'issue'),(OTHER,3,'pr'),C]
                answers=iter(['2', *(p.key_url(k) for k in keys), '', '1', menu_choice, '8', 'SAVE', '0'])
                self.menu.read=lambda _: next(answers)
                self.assertEqual(self.menu.run(),0)
                self.assertEqual(len(self.op.calls),expected)
                self.assertEqual(len(self.menu.store.state.draft.items()),5)
                if menu_choice=='16':
                    self.assertIn('今回GET: 0回','\n'.join(self.output))

    def test_r5_zero_get_after_positive_and_local_edit(self):
        self.op.left=5
        self.planner.add([A,B],('working',))  # 3 GET, 2 left; all succeeded
        self.assertEqual(self.api.calls,3)
        self.assertIn('前回 Open',self.display())
        self.planner.select_events([A],('review',))
        self.api.confirm_recheck=lambda:False
        with self.assertRaisesRegex(p.PlanError,'PUBLIC_TARGET_RECHECK'):
            self.planner.validate_saving()
        self.assertEqual(self.api.calls,0)
        self.assertEqual(len(self.op.calls),3)
        self.assertTrue(all(x.identity is None and not x.attempted for x in self.planner.observations.values()))
        self.assertTrue(all(x.diagnostic=='QUOTA_ESTIMATE_SHORT' for x in self.planner.observations.values()))
        self.assertNotIn('前回 Open',self.display())
        self.assertIn('未照会',self.display())
        self.assertEqual(self.menu.list(refresh=True,cleanup=True),[])
        self.assertEqual(self.api.calls,0)
        self.assertEqual(len(self.op.calls),3)

    def test_explicit_recheck_only_first_necessary_get(self):
        # Single item still requires repository + content.
        self.op.left=3
        self.planner.add([A],('working',))
        self.assertEqual(self.api.calls,2)
        self.api.confirm_recheck=lambda:True
        self.op.left=None  # first response missing reliable header
        with self.assertRaisesRegex(p.PlanError,'PUBLIC_TARGET_RECHECK'):
            self.planner.validate_saving()
        self.assertEqual(self.api.calls,1)
        self.assertEqual(self.planner.observations[A].diagnostic,'QUOTA_UNKNOWN')
        # Establish a positive-but-insufficient quota without a server fence.
        self.api.budget.observe(headers(1,reset=self.clock.now()+timedelta(minutes=30)),200)
        self.op.left=1  # first GET reaches 0, content forbidden
        with self.assertRaisesRegex(p.PlanError,'PUBLIC_TARGET_RECHECK'):
            self.planner.validate_saving()
        self.assertEqual(self.api.calls,1)
        self.assertFalse(self.planner.observations[A].attempted)
        self.op.left=60
        self.planner.refresh(); self.assertEqual(self.api.calls,0)  # server fence not waived

    def test_reset_or_stale_recheck_actual_fresh(self):
        self.op.left=3
        self.planner.add([A],('working',))
        self.api.confirm_recheck=lambda:False
        self.assertEqual(self.planner.refresh()[A].diagnostic,'QUOTA_ESTIMATE_SHORT')
        self.clock.advance(301)
        self.op.left=60
        self.assertEqual(self.planner.refresh()[A].identity,identity(A))
        self.assertEqual(self.api.calls,2)

    def test_partial_rate_error_old_success_not_refreshed(self):
        for status in (403,429):
            with self.subTest(status=status):
                self.setUp()
                self.planner.add([A,B,C],('working',))
                self.op.overrides[REPO+'/pulls/2']=urllib.error.HTTPError('unused',status,'PRIVATE',headers(0),io.BytesIO(b'PRIVATE'))
                rows=self.planner.refresh()
                self.assertEqual(rows[A].identity,identity(A))
                self.assertIsNone(rows[B].identity)
                self.assertFalse(rows[C].attempted)
                text=self.display()
                self.assertIn('前回 Open',text)
                self.assertIn('PUBLIC_RATE_LIMIT',text)
                self.assertNotIn('PRIVATE',text)
                self.assertEqual(self.api.calls,3)

    def test_failed_add_atomic_and_identity_eviction(self):
        self.planner.add([A],('working',))
        self.op.overrides[OTHER]=dict(full_name=OTHER,id=123,private=True,visibility='private',html_url=f'https://github.com/{OTHER}')
        before=self.planner.staged()
        with self.assertRaises(p.PlanError): self.planner.add([B,C],('working',))
        self.assertEqual(self.planner.staged(),before)
        self.assertNotIn(B,self.planner.display_observations)
        self.op.overrides[REPO]=dict(full_name=REPO,id=999,private=False,visibility='public',html_url=f'https://github.com/{REPO}')
        with self.assertRaises(p.PlanError): self.planner.add([B],('working',))
        self.assertNotIn(A,self.planner.display_observations)
        self.planner.refresh()
        self.assertNotIn('前回 Open',self.display())

    def test_cache_age_mixed_clear_and_discard(self):
        self.planner.add([A],('working',)); self.clock.advance(15)
        self.planner.add([B],('working',))
        out=self.display();self.assertIn('15秒前',out);self.assertIn('0秒前',out)
        self.clock.advance(586)
        out=self.display();self.assertIn('観測期限切れ',out);self.assertIn('前回 Open',out)
        self.clock.wall -= timedelta(seconds=1)
        # wall is monotonic-invalid relative to observation only after drift threshold.
        self.clock.wall += timedelta(seconds=20)
        self.assertIn('時計変化',self.display())
        self.planner.remove([B]);self.assertNotIn(B,self.planner.display_observations)
        self.planner.discard(p.State());self.assertFalse(self.planner.display_observations)

    def test_import_and_unverified_save_remain_local(self):
        self.planner.add([A],('working',))
        self.api.budget.observe(headers(1),200)
        self.api.confirm_recheck=lambda:False
        self.planner.import_policy(raw((A,B)),owner_applied=False)
        self.assertEqual(self.api.calls,0)
        self.assertTrue(all(o.identity is None for o in self.planner.observations.values()))
        self.assertNotIn('前回 Open',self.display())
        self.planner.select_events([A],('review',))
        answers=iter(['SAVE','SAVE_UNVERIFIED'])
        self.menu.read=lambda _: next(answers)
        self.menu.save()
        self.assertEqual(len(self.menu.store.writes),1)
        self.assertIsNone(self.menu.store.state.last_applied)
        self.assertTrue(all(o.identity is None for o in self.planner.observations.values()))

    def test_long_progress_is_bounded_and_no_extra_get(self):
        self.op.delay=3
        self.planner.add([A,B,C],('working',))
        self.assertEqual(len(self.op.calls),5)
        lines=[line for line in self.output if '公開情報確認中:' in line]
        self.assertGreaterEqual(len(lines),1)
        self.assertLessEqual(len(lines),3)
        self.assertIn('公開情報確認終了:', '\n'.join(self.output))
        self.assertTrue(all('GET' in line for line in lines))


class P17QuotaFailureTest(unittest.TestCase):
    def test_429_malformed_retry_and_403_absent_headers_preserve_classification(self):
        for status,h,code in [(429,{'Retry-After':'PRIVATE invalid'},'rate_limit'),(403,None,'http_403'),(403,{'Retry-After':'PRIVATE invalid'},'http_403')]:
            with self.subTest(status=status, headers=h):
                fake=old_schedule.Fake()
                def fail(url,*_):
                    raise urllib.error.HTTPError(url,status,'PRIVATE',h,io.BytesIO(b'PRIVATE'))
                fake.override=fail
                report=fake.report()
                self.assertTrue(report['partial'])
                self.assertIn(code,report['targets'][0]['diagnostics'])
                self.assertNotIn('PRIVATE',s.render(report)+str(report))

    def test_timeout_after_quota_observation_is_unknown(self):
        fake=old_schedule.ScheduleStatusTests().normal()
        original=fake.open
        def wrapped(req,timeout):
            if len(fake.requests)>=7:
                raise TimeoutError('PRIVATE')
            response=original(req,timeout)
            response.headers.update(headers(50,reset=old_schedule.NOW+timedelta(minutes=30)))
            return response
        fake.open=wrapped
        result=fake.report()
        self.assertTrue(result['partial'])
        self.assertIn('timeout',result['targets'][1]['diagnostics'])
        self.assertIsNone(result['api_budget']['remaining'])
        self.assertIsNone(result['api_budget']['reset_utc'])
        self.assertEqual(result['rate_observation']['previous']['remaining'],50)
        self.assertNotIn('PRIVATE',s.render(result)+str(result))
