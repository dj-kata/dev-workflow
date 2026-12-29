"""R11: every observed tip is an in-process fence; synthetic repositories only."""
from itertools import chain, repeat
from unittest import TestCase
from unittest.mock import Mock, patch

from tools import project_result_reader as rd
from tools import project_result_client as cl
from tools import projectctl as ctl
from tools import project_request_ledger as l
from test_project_request_ledger import D1
import test_project_result_races as races
import test_project_result as fixtures


class HeadFences(TestCase):
    def setup(self):
        return races.Races().setup("succeeded")

    def poll(self,p,e,f,*,ledger=None,witness=None,project=True):
        before=(list(p.l.writes),list(p.w.writes))
        floor_before=dict(f.value)
        with patch.object(p.l,"head",side_effect=ledger or p.l.head), \
             patch.object(p.w,"head",side_effect=witness or p.w.head), \
             patch.object(rd,"project_current",return_value="match" if project else "not_configured"):
            ans,secs,progress=races.Races().poll(p.fresh(),e,f)
        self.assertEqual(before,(p.l.writes,p.w.writes))
        cl.validate_result(ans)
        if ans["hold"]=="inconsistent":
            self.assertEqual(f.count,0)
            self.assertEqual(f.value,floor_before)
            self.assertEqual(ans["receipt"],"unverified")
            self.assertIsNone(ans["binding"])
            self.assertIsNone(ans["run_id"])
            self.assertNotIn("OBSERVED",progress)
            # Even with all other evidence favorable, no integrated TERMINAL.
            p12=fixtures.HistoricAndUX()
            p12.setUp()
            try:
                state=p12.phase("posted")
                state["pending"]["request_id"]=e.comment_id
                state["pending"]["digest"]=e.digest
                with p12.store.lock(): p12.store.save(state)
                positive=rd.result(binding=rd.receipt_binding(e),receipt="succeeded",
                    identity="exact",hold="none",project="match",run_id=40,
                    apply=True,diagnostic="P10_RECEIPT_OBSERVED")
                positive_evidence=(positive,"verified",222,"success","not_observed","match","verified")
                self.assertIsNotNone(cl.terminal_evidence_key(state,positive_evidence))
                evidence=(ans,"verified",222,"success","not_observed","match","verified")
                self.assertIsNone(cl.terminal_evidence_key(state,evidence))
                # End-to-end menu must not offer the integrated TERMINAL
                # candidate or alter the journal. Decline manual recovery.
                reader=Mock()
                reader.inquire.return_value=evidence
                prompts=[]
                owner=ctl.Controller(p12.gateway,p12.store,clock=p12.clock,
                    ask=lambda prompt:prompts.append(prompt) or "",
                    output=p12.out.append,result_client=reader)
                self.assertEqual(owner.run("menu"),"PENDING")
                self.assertNotIn("解除候補：", "\n".join(p12.out))
                self.assertFalse(any("TERMINAL" in text for text in prompts))
                with p12.store.lock(): self.assertEqual(p12.store.load(),state)
                self.assertEqual(p12.gh.write_log,[])
            finally:
                p12.doCleanups()
        return ans,secs,progress

    @staticmethod
    def seq(*heads):
        return chain(heads,repeat(heads[-1]))

    def prepare(self,p,ident=999,run=41):
        old=p.w.tip
        p.l.fail_before_advance=True
        with self.assertRaises(l.LedgerError):
            p.claim(ident,run,book=p.fresh())
        self.assertNotEqual(p.w.tip,old)
        return old,p.w.tip

    def finish(self,p,ident=999,run=41):
        book=p.fresh()
        p.claim(ident,run,book=book)
        book.finish(ident,D1,run,"succeeded")
        return p.l.tip,p.w.tip

    def test_review_exact_witness_rollback(self):
        p,e,f=self.setup()
        a,b=self.prepare(p)
        ans,_,progress=self.poll(p,e,f,witness=self.seq(a,b,b,a))
        self.assertEqual(ans["hold"],"inconsistent")
        self.assertEqual(ans["diagnostic"],"P10_FLOOR_ROLLBACK")
        self.assertIn("RECHECK",progress)

    def test_review_control_prepare_retained(self):
        p,e,f=self.setup()
        a,b=self.prepare(p)
        ans,_,_=self.poll(p,e,f,witness=self.seq(a,b,b))
        self.assertEqual(ans["hold"],"witness_pending")
        self.assertEqual(ans["receipt"],"unverified")
        self.assertEqual(f.count,0)

    def test_ledger_and_both_rollback_after_observed_future(self):
        for both in (False,True):
            with self.subTest(both=both):
                p,e,f=self.setup()
                la,wa=p.l.tip,p.w.tip
                lb,wb=self.finish(p)
                # L's final head comparison short-circuits W on the first
                # attempt. The diagnostic reread sees WB only in both case.
                ws=self.seq(wa,wb,wa) if both else self.seq(wa)
                ans,_,_=self.poll(p,e,f,ledger=self.seq(la,lb,lb,la),witness=ws)
                self.assertEqual(ans["diagnostic"],"P10_FLOOR_ROLLBACK")

    def test_competing_valid_branches_do_not_satisfy_observed_tip(self):
        p,e,f=self.setup()
        la,wa=p.l.tip,p.w.tip
        lb,wb=self.finish(p,999,41)
        p.l.tip,p.w.tip=la,wa
        lc,wc=self.finish(p,1000,42)
        self.assertNotEqual(lb,lc)
        self.assertNotEqual(wb,wc)
        ans,_,_=self.poll(p,e,f,ledger=self.seq(la,lb,lb,lc),witness=self.seq(wa,wb,wc))
        self.assertEqual(ans["diagnostic"],"P10_FLOOR_ROLLBACK")

    def test_multiple_conflicts_then_rollback(self):
        p,e,f=self.setup()
        a,b=self.prepare(p)
        p.recover("abort")
        c=p.w.tip
        ans,_,progress=self.poll(p,e,f,witness=self.seq(a,b,b,b,c,c,b))
        self.assertEqual(ans["diagnostic"],"P10_FLOOR_ROLLBACK")
        self.assertEqual(progress.count("RECHECK"),2)

    def test_multiple_forward_competitions_then_valid_final(self):
        p,e,f=self.setup()
        a,b=self.prepare(p)
        p.recover("abort")
        c=p.w.tip
        ans,_,progress=self.poll(p,e,f,witness=self.seq(a,b,b,b,c,c,c))
        self.assertEqual(ans["receipt"],"succeeded")
        self.assertEqual(ans["hold"],"none")
        self.assertEqual(f.count,1)
        self.assertEqual(f.value["witness"],c)
        self.assertEqual(progress.count("RECHECK"),2)

    def test_project_final_head_check_does_not_lose_observed_head(self):
        p,e,f=self.setup()
        a,b=self.prepare(p)
        # First pair is stable at A. The post-Project pair's final head
        # read sees B, then a fresh observation sees A again.
        ans,_,progress=self.poll(p,e,f,witness=self.seq(a,a,a,b,b,a))
        self.assertEqual(ans["diagnostic"],"P10_FLOOR_ROLLBACK")
        self.assertIn("RECHECK",progress)

    def test_head_seen_only_in_diagnostic_reread_is_a_fence(self):
        p,e,f=self.setup()
        la,wa=p.l.tip,p.w.tip
        lb,wb=self.finish(p,999,41)
        # L changes in final comparison. W B is observed only during
        # exception-path diagnostic reread; next pair is L B, W A.
        # Instead of letting W A win, fail closed (even if W later
        # restores B, this particular observation has already regressed).
        ans,_,_=self.poll(p,e,f,ledger=self.seq(la,lb,lb,lb),
                          witness=self.seq(wa,wb,wa,wb))
        self.assertEqual(ans["hold"],"inconsistent")

    def test_fetch_tip_not_present_in_later_valid_snapshot_is_fence(self):
        p,e,f=self.setup()
        a,b=self.prepare(p)
        # Simulate the P10 transport's retained actual fetched tip (not
        # just the requested REST SHA) followed by a cached prior head.
        p.w.fetch_race_heads={a,b}
        ans,_,_=self.poll(p,e,f,witness=self.seq(a))
        self.assertEqual(ans["diagnostic"],"P10_FLOOR_ROLLBACK")

    def test_known_fork_or_tamper_never_advances_floor(self):
        for scenario in ("epoch","checkpoint","corrupt"):
            with self.subTest(scenario=scenario):
                p,e,f=self.setup()
                book=p.fresh()
                if scenario=="epoch":
                    book.witness.generation="e"*32
                elif scenario=="checkpoint":
                    book.checkpoint="f"*40
                else:
                    p.l.blobs[next(iter(p.l.blobs))]=b"not a valid record"
                ans,_,progress=races.Races().poll(book,e,f)
                self.assertEqual(ans["hold"],"inconsistent")
                self.assertEqual(f.count,0)
                self.assertNotIn("OBSERVED",progress)

    def test_prepare_ledger_finalize_within_one_inquiry(self):
        p,e,f=races.Races().setup("started")
        la=p.l.tip
        p.l.fail_after_advance=True
        with self.assertRaises(l.LedgerError):
            p.book.finish(e.comment_id,e.digest,40,"succeeded")
        lb,wb=p.l.tip,p.w.tip
        p.recover("finalize")
        wc=p.w.tip
        ans,_,progress=self.poll(p,e,f,ledger=self.seq(la,lb),
                                 witness=self.seq(wb,wb,wb,wb,wc))
        self.assertEqual(ans["receipt"],"succeeded")
        self.assertEqual(ans["hold"],"none")
        self.assertIn("RECHECK",progress)
        self.assertIn("PREPARE",progress)
        self.assertEqual(f.count,1)
        self.assertEqual(f.value,{"ledger":lb,"witness":wc})
