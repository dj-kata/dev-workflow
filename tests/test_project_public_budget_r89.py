"""P19 R8/R9: full owner menu path, controlled clocks and anonymous HTTP."""
from datetime import timedelta
import unittest

from tools import project_standing_plan as p
from tools import project_public_budget_core as c
from tools import project_schedule_status as s
from test_project_public_budget import Clock, DynamicOpener, headers
from test_project_standing_plan import REPO, OTHER, MemoryStore, A
import test_project_schedule_status as old_schedule


class R89Menu(unittest.TestCase):
    def fixture(self, drift=0):
        clock = Clock()
        opener = DynamicOpener(clock, left=42)
        api = p.PublicMetadata(opener=opener, now=clock.now, monotonic=clock.monotonic)
        out, starts, before = [], [], []
        keys = [(REPO,25,"issue"), (OTHER,61,"issue"), (OTHER,75,"pr"),
                (OTHER,92,"issue"), (OTHER,93,"issue"), (OTHER,61,"issue")]
        choices = iter(['10','3','SET','2', *(p.key_url(k) for k in keys), '', '1',
                        '16','16','4','','1','4','1 2 3','3','16','7','8','SAVE','16','0'])
        menu = p.Menu(MemoryStore(), api, write=out.append, now=clock.now)
        def read(prompt):
            answer = next(choices)
            if prompt == "選択: ":
                before.append((answer,len(opener.calls)))
                if answer == "1":
                    clock.advance(107)
                    clock.wall += timedelta(seconds=drift)
                elif answer == "8":
                    clock.advance(105)
            return answer
        menu.read = read
        orig = api.progress
        def progress(phase, *args):
            if phase == "start":
                starts.append((args[-1], api.budget.report()["recent_remaining"]))
            orig(phase,*args)
        api.progress = progress
        self.assertEqual(menu.run(),0)
        self.assertEqual(len(opener.calls),21)
        self.assertEqual(len(menu.store.state.draft.items()),5)
        self.assertEqual([n for action,n in before if action=="16"],[7,7,14,21])
        self.assertEqual(len(menu.store.writes),1)
        return starts,"\n".join(out)
    def test_owner_sequence_same_instance_and_fresh_estimates(self):
        starts,out=self.fixture()
        self.assertEqual(starts,[("unknown",None),("ok",35),("ok",28)])
        self.assertIn("35/60",out)
        self.assertIn("28/60",out)
        self.assertIn("107秒前",out)
        self.assertIn("105秒前",out)
        self.assertNotIn("制限の種類は不明",out)
        self.assertNotIn("Retry-After: 不明",out)
        self.assertNotIn("再試行まで: 不明",out)
    def test_owner_sequence_clock_change_reproduces_unknown(self):
        starts,out=self.fixture(drift=6)
        self.assertEqual(starts,[("unknown",None),("unknown",None),("ok",28)])
        self.assertIn("QUOTA_CLOCK_RECHECK",out)
        self.assertIn("時計変化",out)
    def test_quota_reasons_and_safe_rendering(self):
        for reason,mode in [("no_observation","none"),("age_expired","age"),
                            ("reset_elapsed","reset"),("clock_changed","clock"),
                            ("header_incomplete","missing"),("resource_mismatch","resource"),
                            ("header_invalid","invalid")]:
            with self.subTest(reason=reason):
                clk=Clock()
                b=c.ApiBudget(now=clk.now,monotonic=clk.monotonic)
                if mode!="none":
                    h=headers(35,reset=clk.now()+timedelta(seconds=60 if mode=="reset" else 1800))
                    if mode=="missing": h.pop("X-RateLimit-Limit")
                    if mode=="resource": h["X-RateLimit-Resource"]="search"
                    if mode=="invalid": h["X-RateLimit-Limit"]="PRIVATE"
                    b.observe(h,200)
                    if mode=="age": clk.advance(301)
                    if mode=="reset": clk.advance(61)
                    if mode=="clock": clk.wall += timedelta(seconds=6)
                r=b.report()
                self.assertEqual(r["reason"],reason)
                self.assertIsNone(r["recent_remaining"])
                self.assertNotIn("PRIVATE",str(r))
    def test_p17_normal_does_not_have_unknown_restriction_placeholder(self):
        fake=old_schedule.ScheduleStatusTests().normal()
        report=fake.report()
        display=s.render(report)
        self.assertNotIn("Retry-After: 不明", display)
        self.assertNotIn("制限種別不明", display)
