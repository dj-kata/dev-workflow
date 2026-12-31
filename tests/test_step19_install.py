"""Step19: exercise all three reviewed distributions in one synthetic HOME."""
from pathlib import Path
import subprocess
import sys
import unittest

import test_project_result_install as r
import test_project_standing_plan_install as a
import test_project_schedule_install as s
from test_project_standing_plan import START, END

P13 = "c6b4467e8f5e1089c8152f54a157b1c4faf1d078"
P17 = "3a1d7ded0de43efc0276a0382d9fcddd359ad1c0"


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux/WSL installer")
class CombinedInstall(unittest.TestCase):
    def test_schedule_independent(self):
        s.ScheduleInstall.setUpClass()
        case = s.ScheduleInstall()
        case.setUp()
        self.addCleanup(case.doCleanups)
        self.addCleanup(case.tearDown)
        case._reviewed_r4_transition(P17)

    def test_standing_independent(self):
        case = a.R13Install()
        case.old = P13
        case.setUp()
        self.addCleanup(case.doCleanups)
        case._reviewed_r4_transition(P13)

    def check_mixed(self, case, dest):
        for root in (case.dest, dest):
            subprocess.run(["/usr/bin/python3", "-I", "-B", "-c",
                            "import sys; sys.path.insert(0,sys.argv[1]); "
                            "from project_api import load_config; "
                            "assert set(load_config().repositories)=="
                            "{'dj-kata/dev-workflow','dj-kata/sdvx_helper'}",
                            str(root / "tools")], check=True, env=case.env, timeout=10)

    def test_upgrade_then_rollback_in_reverse_order(self):
        a13 = a.R13Install()
        a13.repo = a.ROOT
        a13.old, a13.oldtree = a13._git_version(P13)
        a13.new, a13.newtree = a13._git_version(r.git("rev-parse","HEAD").decode().strip())
        if a13.new == P13:
            self.skipTest("requires committed PR-A")
        a13.setUp()
        self.addCleanup(a13.doCleanups)
        a13.install_old()
        home = a13.home
        dest, _, marker, store, _ = r.IndependentInstall().setup_case(home, r.OLD59)
        s.ScheduleInstall.setUpClass()
        sched = s.ScheduleInstall()
        sched.home = home
        sched.parent = home / ".local/lib"
        sched.dest = sched.parent / "dev-workflow-p17"
        sched.marker = sched.dest / "REVIEWED_SHA"
        sched.runtime = sched.dest / s.REL
        sched.install_old(sha=P17)
        snapshot = (marker.read_bytes(), store.path.read_bytes(), store.lock_path.stat().st_ino)
        script = (r.ROOT / "docs/projectctl-owner-result.md").read_text(
            encoding="utf-8").split("~~~bash\n", 1)[1].split("~~~", 1)[0]

        def switch(old, new):
            rc, output = r.run_pty(["bash","-c",script], dict(
                HOME=str(home), PATH="/usr/bin:/bin", LC_ALL="C.UTF-8", OLD_SHA=old, NEW_SHA=new))
            self.assertEqual(rc, 0, output)
            self.assertEqual(snapshot, (marker.read_bytes(), store.path.read_bytes(),
                                        store.lock_path.stat().st_ino))
            self.check_mixed(a13, dest)

        switch(r.OLD59, a13.new)
        a13.assert_ok(a13.run_script("update"))
        self.check_mixed(a13, dest)
        sched.require_success(sched.run_guide(old=P17))
        sched.verify(sched.new)
        sched.require_success(sched.run_guide(old=sched.new, new=P17))
        sched.verify(P17)
        p = a.p
        key = ("dj-kata/stream_helper_core", 1, "issue")
        scope = p.LocalScope(START, END, ((key, frozenset({"working"})),))
        with p.LocalStore(a13.state) as st:
            initial = st.load()
            st.save(p.State(draft=p.Proposal(scope, ((key, (p.REPOSITORY_IDS[key[0]], 321)),))))
        before = a13.snapshot()

        def rollback():
            return a13.run_script("rollback", old=(a13.new, a13.newtree),
                                  new=(a13.old, a13.oldtree))

        result = rollback()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("STATE_TARGET_INCOMPATIBLE", result.stderr)
        a13.verify(a13.dest, a13.new)
        self.assertEqual(a13.snapshot(), before)
        # Simulate owner removal of the local-only draft using current schema.
        with p.LocalStore(a13.state) as st:
            st.load()
            st.save(initial)
        a13.assert_ok(rollback())
        a13.verify(a13.dest, P13)
        self.check_mixed(a13, dest)
        switch(a13.new, r.OLD59)
