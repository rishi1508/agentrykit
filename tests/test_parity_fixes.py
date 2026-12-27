"""The reference cockpit's late fixes, generic: lane env + port offsets, a gate that yields to queued
browser jobs, gate nice (its own and the other jobs'), the pre-gate waiting while a gate tests, and a result
line for every merge outcome. Fake jobs only."""
import os
import threading
import time
import unittest
from unittest import mock

from agentrykit import merge, slots, worktree
from agentrykit._ccommon import load_config, read_events, state_dir
from c_helpers import TempRepo


def _until(pred, secs=5.0):
    end = time.monotonic() + secs
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.05)
    return False


class LaneEnvTest(unittest.TestCase):
    def setUp(self):
        self.r = TempRepo('[limits]\nbrowser_slots = 2\nslot_port_step = 20000\n')
        self.root = self.r.root
        self.cfg = load_config(self.root)

    def tearDown(self):
        self.r.cleanup()

    def test_second_lane_gets_its_index_and_port_offset(self):
        out = self.r.base / "env.txt"
        cmd = f'echo "$AK_SLOT_KIND $AK_SLOT_INDEX $AK_SLOT_PORT_OFFSET" > {out}'
        with slots.acquire(self.root, "browser", self.cfg):          # lane 0 taken
            self.assertEqual(slots.run_in_slot(self.root, "browser", cmd, cfg=self.cfg, wait_max=3), 0)
        self.assertEqual(out.read_text().split(), ["browser", "1", "20000"])
        self.assertEqual(slots.run_in_slot(self.root, "browser", cmd, cfg=self.cfg, wait_max=3), 0)
        self.assertEqual(out.read_text().split(), ["browser", "0", "0"])

    def test_no_step_means_offset_zero(self):
        self.assertEqual(slots.slot_env({}, "heavy", 3)["AK_SLOT_PORT_OFFSET"], "0")


class GateYieldTest(unittest.TestCase):
    def setUp(self):
        self.r = TempRepo('[limits]\ngate_yields_to = ["browser"]\n')
        self.root = self.r.root
        self.cfg = load_config(self.root)

    def tearDown(self):
        self.r.cleanup()

    def test_gate_lets_a_queued_browser_job_go_first(self):
        done = []
        with mock.patch.object(slots, "mem_available_gb", return_value=64.0):
            with slots.acquire(self.root, "browser", self.cfg):
                t = threading.Thread(target=lambda: done.append(
                    slots.run_in_slot(self.root, "browser", "true", cfg=self.cfg, wait_max=10)))
                t.start()
                self.assertTrue(_until(lambda: slots.waiting_count(self.root, ["browser"]) == 1))
                got = {}

                def peek():
                    time.sleep(0.4)
                    got["w"] = slots.status(self.root, self.cfg)["gate"]["waiting"]

                p = threading.Thread(target=peek)
                p.start()
                self.assertEqual(slots.run_in_slot(self.root, "gate", "true", cfg=self.cfg, wait_max=0.8), 125)
                p.join()
                self.assertEqual(got["w"][0]["why"], "letting 1 queued browser job(s) go first")
            t.join()
            self.assertEqual(done, [0])
            # nothing queued any more: the gate starts at once
            self.assertEqual(slots.run_in_slot(self.root, "gate", "true", cfg=self.cfg, wait_max=2), 0)

    def test_yield_is_capped(self):
        self.cfg["limits"]["gate_yield_max_min"] = 0
        with mock.patch.object(slots, "mem_available_gb", return_value=64.0):
            with slots.acquire(self.root, "browser", self.cfg):
                t = threading.Thread(target=lambda: slots.run_in_slot(self.root, "browser", "true",
                                                                      cfg=self.cfg, wait_max=10))
                t.start()
                self.assertTrue(_until(lambda: slots.waiting_count(self.root, ["browser"]) == 1))
                self.assertEqual(slots.run_in_slot(self.root, "gate", "true", cfg=self.cfg, wait_max=2), 0)
            t.join()

    def test_only_a_gate_yields(self):
        self.assertEqual(slots.yield_kinds(self.cfg, "heavy"), [])
        self.assertEqual(slots.yield_kinds({"limits": {"gate_yields_to": ["gate", "nope", "browser"]}}, "gate"),
                         ["browser"])


class GateNiceTest(unittest.TestCase):
    def setUp(self):
        self.r = TempRepo('[limits]\nnice_during_gate = 7\n')
        self.root = self.r.root
        self.cfg = load_config(self.root)

    def tearDown(self):
        self.r.cleanup()

    def test_other_slot_jobs_are_pushed_down_while_a_gate_runs(self):
        base = os.nice(0)
        if base >= 7:
            self.skipTest("the test runner is already at nice >= 7")
        t = threading.Thread(target=lambda: slots.run_in_slot(self.root, "heavy", "sleep 3", cfg=self.cfg))
        # as inside a gate: elsewhere `ak slot run` starts its command at nice 19 already
        with mock.patch.object(slots, "mem_available_gb", return_value=64.0), mock.patch.dict(os.environ, AK_GATE="1"):
            t.start()
            self.assertTrue(_until(lambda: any(h.get("pgid") for h in slots.holders(self.root, "heavy"))))
            pg = slots.holders(self.root, "heavy")[0]["pgid"]
            self.assertEqual(slots.nice_others(self.root, self.cfg), [pg])
            self.assertEqual(os.getpriority(os.PRIO_PGRP, pg), 7)
            self.assertEqual(slots.nice_others(self.root, self.cfg), [])      # already there: left alone
            self.assertEqual(slots.nice_others(self.root, {"limits": {}}), [])  # off by default
            t.join()
        self.assertIn("slot_reniced", [e["kind"] for e in read_events(self.root)])

    def test_gate_runs_at_gate_nice(self):
        out = self.r.base / "nice.txt"
        log = self.r.base / "gate.log"
        rc, _ = merge.run_cmd(f"python3 -c 'import os; print(os.nice(0))' > {out}", self.root, 1, log, nice=5)
        self.assertEqual(rc, 0)
        self.assertEqual(int(out.read_text()), min(19, os.nice(0) + 5))

    def test_tick_runs_while_the_command_runs_and_timeout_still_stops_it(self):
        ticks = []
        rc, _ = merge.run_cmd("sleep 0.5", self.root, 1, self.r.base / "a.log", tick=lambda: ticks.append(1),
                              tick_sec=0.1)
        self.assertEqual(rc, 0)
        self.assertGreaterEqual(len(ticks), 3)
        rc, tail = merge.run_cmd("sleep 30", self.root, 0.01, self.r.base / "b.log", tick=lambda: None,
                                 tick_sec=0.1)
        self.assertEqual(rc, 124)
        self.assertIn("timed out", tail)


GATE_CFG = '''
[commands]
gate = "true"
[worktree]
dir = "../wt"
'''


class PreGateAndResultsTest(unittest.TestCase):
    def setUp(self):
        self.r = TempRepo(GATE_CFG)
        self.root = self.r.root
        self.cfg = load_config(self.root)

    def tearDown(self):
        self.r.cleanup()

    def wt(self, t):
        w = worktree.new(self.root, t, cfg=self.cfg)
        self.r.commit_on(w, f"{t}.txt", t)
        return w

    def test_pre_gate_waits_while_a_gate_tests(self):
        self.cfg["commands"]["pre_gate_wait_gate_min"] = 1
        release = threading.Event()

        def hold():
            with slots.acquire(self.root, "gate", self.cfg, label="merge T-0"):
                release.wait(5)

        h = threading.Thread(target=hold)
        h.start()
        self.assertTrue(_until(lambda: slots.holders(self.root, "gate")))
        threading.Timer(0.6, release.set).start()
        t0 = time.monotonic()
        self.assertTrue(merge.wait_gate_idle(self.root, self.cfg, "T-1", poll=0.05))
        self.assertGreaterEqual(time.monotonic() - t0, 0.5)
        h.join()

    def test_pre_gate_gives_up_after_the_cap(self):
        self.cfg["commands"]["pre_gate_wait_gate_min"] = 0.005     # 0.3 s
        release = threading.Event()

        def hold():
            with slots.acquire(self.root, "gate", self.cfg):
                release.wait(5)

        h = threading.Thread(target=hold)
        h.start()
        try:
            self.assertTrue(_until(lambda: slots.holders(self.root, "gate")))
            self.assertFalse(merge.wait_gate_idle(self.root, self.cfg, "T-1", poll=0.05))
        finally:
            release.set()
            h.join()
        self.assertIn("pre_gate_wait_gave_up", [e["kind"] for e in read_events(self.root)])

    def test_off_by_default(self):
        with slots.acquire(self.root, "gate", self.cfg):
            self.assertTrue(merge.wait_gate_idle(self.root, self.cfg, "T-1"))

    def results(self):
        return (state_dir(self.root) / "logs" / "merge-results.log").read_text()

    def test_every_outcome_is_logged(self):
        self.assertEqual(merge.merge_one(self.root, self.wt("T-1"), cfg=self.cfg).code, merge.OK)
        self.cfg["commands"]["gate"] = "exit 3"
        self.assertEqual(merge.merge_one(self.root, self.wt("T-2"), cfg=self.cfg).code, merge.RED)
        merge.freeze(self.root, "release")
        self.assertEqual(merge.merge_one(self.root, self.wt("T-3"), cfg=self.cfg).code, merge.FROZEN)
        merge.frozen_file(self.root).unlink()
        self.assertEqual(merge.merge_train(self.root, ["T-404"], cfg=self.cfg).code, merge.CANNOT)
        lines = self.results().splitlines()
        self.assertEqual([ln.split(" ", 2)[2].split(":")[0] for ln in lines],
                         ["T-1", "T-2", "T-3", "train T-404"])
        self.assertEqual([ln.split(": ", 1)[1].split()[0] for ln in lines], ["MERGED", "RED", "FROZEN", "CANNOT"])
        ev = [e for e in read_events(self.root) if e["kind"] == "merge_result"]
        self.assertEqual([e["result"] for e in ev], ["MERGED", "RED", "FROZEN", "CANNOT"])

    def test_a_conflict_is_logged(self):
        w = self.wt("T-5")
        (self.root / "T-5.txt").write_text("main's own\n")
        self.r.commit_on(self.root, "T-5.txt", "main's own\n")
        self.assertEqual(merge.merge_one(self.root, w, cfg=self.cfg).code, merge.CONFLICT)
        self.assertIn("T-5: CONFLICT conflicts with main in: T-5.txt", self.results())

    def test_an_exception_is_logged_and_raised(self):
        with mock.patch.object(merge, "_merge_one", side_effect=slots.NoSlot("no gate slot within 1s")):
            with self.assertRaises(slots.NoSlot):
                merge.merge_one(self.root, self.wt("T-6"), cfg=self.cfg)
        self.assertIn("T-6: ERROR NoSlot: no gate slot within 1s", self.results())


if __name__ == "__main__":
    unittest.main()
