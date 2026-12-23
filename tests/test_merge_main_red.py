"""Before a red train bisects, the
tests its gate log names as failed are re-run on bare main. When main fails them too, nothing is bisected or
blamed: the train waits, out of the gate slot and the queue, until main moves (a fix landed), then gates again
whole. Main green for them = the train's own red: bisect as before."""
import threading
import time
import unittest
from unittest import mock

from agentrykit import merge, slots, worktree
from agentrykit._ccommon import load_config, log_event, read_events
from c_helpers import TempRepo, sh

# Red while a `bug` file is in the tree, naming a pytest-style failed test; the re-run says which command ran.
RED = ("rc=0; if [ -e bug ]; then echo 'FAILED tests/test_m.py::test_scope - boom'; rc=1; fi; "
       "if [ -e own ]; then echo 'FAILED tests/test_m.py::test_own - boom'; rc=1; fi; [ $rc = 0 ]")
SCOPE = "tests/test_m.py::test_scope"
CFG = f'''
[commands]
gate = "echo gate >> RAN; {RED}"
gate_rerun = "echo rerun >> RAN; {RED} # {{tests}}"
[worktree]
dir = "../wt"
'''


def until(f, secs=30.0):
    end = time.monotonic() + secs
    while time.monotonic() < end:
        if f():
            return True
        time.sleep(0.05)
    return False


class Base(unittest.TestCase):
    main_bug = True

    def setUp(self):
        self.r = TempRepo("")
        self.root = self.r.root
        self.ran = self.r.base / "ran.log"
        self.r.write_config(CFG.replace("RAN", str(self.ran)))
        (self.root / "tests").mkdir()
        (self.root / "tests" / "test_m.py").write_text("def test_scope(): ...\n")
        if self.main_bug:
            (self.root / "bug").write_text("x\n")
        sh("git add -A && git commit -qm 'main as it is'", self.root)
        self.cfg = load_config(self.root)
        p = mock.patch.object(merge, "MAIN_FIX_POLL", 0.05)
        p.start()
        self.addCleanup(p.stop)

    def tearDown(self):
        self.r.cleanup()

    def wt(self, t, name, text="x\n", rm=""):
        w = worktree.new(self.root, t, cfg=self.cfg)
        if rm:
            sh(f"git rm -q {rm}", w)
        if name:
            (w / name).write_text(text)
        sh(f"git add -A && git commit -qm '{t} work'", w)
        return w

    def runs(self):
        return self.ran.read_text().split() if self.ran.exists() else []

    def events(self, kind):
        return [e for e in read_events(self.root) if e.get("kind") == kind]

    def fix_main(self):
        res = merge.merge_one(self.root, self.wt("T-9", "", rm="bug"), cfg=self.cfg)
        self.assertEqual(res.code, merge.OK, res.message)


class MainRedTrainWaits(Base):

    def test_a_train_red_on_mains_own_failure_waits_for_the_fix_and_gates_again_whole(self):
        self.wt("T-1", "a")
        self.wt("T-2", "b")
        out = {}
        th = threading.Thread(target=lambda: out.setdefault(
            "res", merge.merge_train(self.root, ["T-1", "T-2"], cfg=self.cfg)))
        th.start()
        self.assertTrue(until(lambda: self.events("main_red")), "no main_red")
        ev = self.events("main_red")[0]
        self.assertEqual(ev["tests"], ["tests/test_m.py::test_scope"])
        self.assertEqual(sorted(ev["tickets"]), ["T-1", "T-2"])
        # waiting: no gate slot held, no (red) candidate another gate would wait beside
        self.assertTrue(until(lambda: not slots.holders(self.root, "gate")))
        self.assertEqual(merge.candidates(self.root), [])
        self.fix_main()                                        # the fix gates alone meanwhile, and lands
        th.join(60)
        res = out["res"]
        self.assertEqual(res.code, merge.OK, res.message)
        self.assertEqual(sorted(res.merged), ["T-1", "T-2"])
        self.assertEqual(res.failed, [])
        # train red; its failed test re-run on the merged tree (flake check), then on bare main: red too; the fix's
        # gate; the whole train again. Never a bisect half
        self.assertEqual(self.runs(), ["gate", "rerun", "rerun", "gate", "gate"])
        self.assertEqual(self.events("gate_failed"), [])
        log = sh(["git", "log", "--format=%s", "main"], self.root)
        self.assertLess(log.index("T-1"), log.index("T-9"))      # landed above the fix

    def test_queued_merges_batched_on_a_red_main_wait_too_and_do_not_block_the_fix(self):
        w1, w2 = self.wt("T-1", "a"), self.wt("T-2", "b")
        hold, out = threading.Event(), {}

        def holder():
            with slots.acquire(self.root, "gate", self.cfg):
                hold.wait(30)
        h = threading.Thread(target=holder)
        h.start()
        self.assertTrue(until(lambda: slots.holders(self.root, "gate")))
        ths = [threading.Thread(target=lambda t=t, w=w: out.setdefault(t, merge.merge_one(self.root, w, cfg=self.cfg)))
               for t, w in (("T-1", w1), ("T-2", w2))]
        for th in ths:
            th.start()
            until(lambda: len(slots.queued(self.root, "gate")) >= 1 + ths.index(th))
        hold.set()
        h.join(30)
        self.assertTrue(until(lambda: self.events("main_red")), "no main_red")
        self.assertEqual(sorted(self.events("main_red")[0]["tickets"]), ["T-1", "T-2"])   # one batch, both
        self.fix_main()
        for th in ths:
            th.join(60)
        self.assertEqual([out[t].code for t in ("T-1", "T-2")], [merge.OK, merge.OK],
                         [out[t].message for t in ("T-1", "T-2")])
        self.assertEqual(self.events("gate_failed"), [])


class TrainsOwnRedStillBisects(Base):
    main_bug = False

    def test_main_green_on_the_failed_tests_means_bisect_as_before(self):
        self.wt("T-1", "bug")
        self.wt("T-2", "b")
        res = merge.merge_train(self.root, ["T-1", "T-2"], cfg=self.cfg)
        self.assertEqual((res.merged, res.failed), (["T-2"], ["T-1"]), res.message)
        self.assertEqual(self.events("main_red"), [])


class SingleGateOnKnownMainRed(Base):
    """A one-ticket gate whose failures are all tests known red on main (a
    main_red event names them, no green main check since) and fail on bare main again is not red for the ticket:
    it waits for the fix as a train does. Any other failure: red as before."""

    def known(self, sha=None):
        log_event(self.root, "main_red", tests=[SCOPE], tickets=["T-0"], log="x",
                  main=sha or sh(["git", "rev-parse", "main"], self.root))

    def waits_then_lands(self, merge_it):
        out = {}
        th = threading.Thread(target=lambda: out.setdefault("res", merge_it()))
        th.start()
        self.assertTrue(until(lambda: len(self.events("main_red")) == 2), "no main_red")
        ev = self.events("main_red")[1]
        self.assertEqual((ev["tests"], ev["tickets"]), ([SCOPE], ["T-1"]))
        self.assertTrue(until(lambda: not slots.holders(self.root, "gate")))
        self.assertEqual(merge.candidates(self.root), [])
        self.fix_main()
        th.join(60)
        self.assertEqual(out["res"].code, merge.OK, out["res"].message)
        self.assertEqual(out["res"].merged, ["T-1"])
        self.assertEqual(self.events("gate_failed"), [])

    def test_known_main_red_is_read_from_the_state_so_it_survives_a_restart(self):
        self.assertEqual(merge.known_main_red(self.root), set())
        self.known()
        self.assertEqual(merge.known_main_red(self.root), {SCOPE})

    def test_a_single_gate_red_only_on_a_known_main_red_test_waits_for_the_fix(self):
        self.known()
        w = self.wt("T-1", "a")
        self.waits_then_lands(lambda: merge.merge_one(self.root, w, cfg=self.cfg))
        # its gate; the failed test on bare main (red too); the fix's gate; its gate again
        self.assertEqual(self.runs(), ["gate", "rerun", "gate", "gate"])

    def test_a_one_ticket_train_red_only_on_a_known_main_red_test_waits_too(self):
        self.known()
        self.wt("T-1", "a")
        self.waits_then_lands(lambda: merge.merge_train(self.root, ["T-1"], cfg=self.cfg))

    def test_an_unknown_failure_is_red_as_before_without_a_run_on_main(self):
        w = self.wt("T-1", "a")
        res = merge.merge_one(self.root, w, cfg=self.cfg)
        self.assertEqual((res.code, res.failed), (merge.RED, ["T-1"]), res.message)
        self.assertEqual(self.runs(), ["gate"])
        self.assertEqual(self.events("main_red"), [])

    def test_any_other_failure_beside_a_known_one_is_red(self):
        self.known()
        w = self.wt("T-1", "own")
        res = merge.merge_one(self.root, w, cfg=self.cfg)
        self.assertEqual((res.code, res.failed), (merge.RED, ["T-1"]), res.message)
        self.assertEqual(self.runs(), ["gate"])
        self.assertEqual(len(self.events("main_red")), 1)

    def test_a_green_main_check_since_forgets_it(self):
        sha = sh(["git", "rev-parse", "main"], self.root)
        self.known(sha)
        log_event(self.root, "main_check_green", sha=sha)
        self.assertEqual(merge.known_main_red(self.root), set())
        res = merge.merge_one(self.root, self.wt("T-1", "a"), cfg=self.cfg)
        self.assertEqual(res.code, merge.RED, res.message)
        self.assertEqual(self.runs(), ["gate"])

    def test_a_green_main_check_of_an_older_main_does_not(self):
        old = sh(["git", "rev-parse", "main"], self.root)
        self.fix_main()
        sh("git checkout -q main && echo x > bug && git add bug && git commit -qm 'red again'", self.root)
        self.known()
        log_event(self.root, "main_check_green", sha=old)
        self.assertEqual(merge.known_main_red(self.root), {SCOPE})


class SingleGateKnownButMainPasses(Base):
    main_bug = False

    def test_a_known_test_that_passes_on_bare_main_is_the_tickets_red(self):
        log_event(self.root, "main_red", tests=[SCOPE], tickets=["T-0"], log="x",
                  main=sh(["git", "rev-parse", "main"], self.root))
        res = merge.merge_one(self.root, self.wt("T-1", "bug"), cfg=self.cfg)
        self.assertEqual((res.code, res.failed), (merge.RED, ["T-1"]), res.message)
        self.assertEqual(self.runs(), ["gate", "rerun"])
        self.assertEqual(len(self.events("main_red")), 1)


if __name__ == "__main__":
    unittest.main()
