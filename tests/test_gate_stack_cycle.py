"""settle() never sleeps on a wait cycle. A gate stacked on another waits for it to land (settle); if that
gate, through the slots' stacked-on records, waits on this one, neither can ever land. The gate that sees the
cycle logs a stack_cycle event and gates again alone on the real main instead of sleeping.
"""
from __future__ import annotations

import threading
import unittest
from unittest import mock

from agentrykit import merge
from agentrykit._ccommon import read_events
from c_helpers import sh
from test_gate_second_slot import Base, until


class WaitCycle(Base):
    def test_no_cycle_on_a_plain_stack(self):
        merge.publish_candidate(self.root, 1, "m", "h1", ["T-2"])
        merge.publish_candidate(self.root, 0, "h1", "h0", ["T-1"], on={"slot": 1, "head": "h1"})
        self.assertEqual(merge.wait_cycle(self.root, 0, {"slot": 1, "head": "h1"}), [])

    def test_two_gates_on_each_other_are_a_cycle(self):
        merge.publish_candidate(self.root, 0, "h1", "h0", ["T-1"], on={"slot": 1, "head": "h1"})
        merge.publish_candidate(self.root, 1, "h0", "h1", ["T-2"], on={"slot": 0, "head": "h0"})
        self.assertEqual([c["slot"] for c in merge.wait_cycle(self.root, 0, {"slot": 1, "head": "h1"})], [1])

    def test_a_three_gate_cycle_is_found_through_the_chain(self):
        merge.publish_candidate(self.root, 0, "h1", "h0", ["T-1"], on={"slot": 1, "head": "h1"})
        merge.publish_candidate(self.root, 1, "h2", "h1", ["T-2"], on={"slot": 2, "head": "h2"})
        merge.publish_candidate(self.root, 2, "h0", "h2", ["T-3"], on={"slot": 0, "head": "h0"})
        self.assertEqual([c["slot"] for c in merge.wait_cycle(self.root, 0, {"slot": 1, "head": "h1"})], [1, 2])

    def test_a_gate_on_our_old_head_is_no_cycle(self):
        merge.publish_candidate(self.root, 0, "h1", "h0new", ["T-1"], on={"slot": 1, "head": "h1"})
        merge.publish_candidate(self.root, 1, "h0old", "h1", ["T-2"], on={"slot": 0, "head": "h0old"})
        self.assertEqual(merge.wait_cycle(self.root, 0, {"slot": 1, "head": "h1"}), [])   # it restacks itself

    def test_settle_raises_stack_cycle_and_logs_it_instead_of_sleeping(self):
        merge.publish_candidate(self.root, 0, "h1", "h0", ["T-1"], on={"slot": 1, "head": "h1"})
        merge.publish_candidate(self.root, 1, "h0", "h1", ["T-2"], on={"slot": 0, "head": "h0"})
        with mock.patch.object(merge.time, "sleep", side_effect=AssertionError("slept on a cycle")):
            with self.assertRaises(merge.StackCycle):
                merge.settle(self.root, "main", {"slot": 1, "head": "h1", "tickets": ["T-2"]}, idx=0)
        ev = [e for e in read_events(self.root) if e["kind"] == "stack_cycle"]
        self.assertEqual([(e["slot"], e["on"], e["tickets"]) for e in ev], [(0, [1], ["T-2"])])

    def test_settle_still_waits_on_a_plain_stack(self):
        merge.publish_candidate(self.root, 1, "m", "h1", ["T-2"])
        with mock.patch.object(merge.time, "sleep", side_effect=RuntimeError("waited")):
            with self.assertRaises(RuntimeError):
                merge.settle(self.root, "main", {"slot": 1, "head": "h1"}, idx=0)

    def test_wait_red_skips_a_red_gate_built_on_our_old_head_only(self):
        merge.publish_candidate(self.root, 1, "x0", "x1", ["T-2"], on={"slot": 0, "head": "x0"}, red=True)
        with mock.patch.object(merge.time, "sleep", side_effect=AssertionError("waited on a gate on us")):
            merge.wait_red(self.root, 0, {"x0"})                     # on what we published before
        with mock.patch.object(merge.time, "sleep", side_effect=RuntimeError("waited")):
            with self.assertRaises(RuntimeError):                   # a new gate in slot 0 waits
                merge.wait_red(self.root, 0)


class ATrainOnACycleGatesAloneOnMain(Base):
    def test_the_gate_lands_alone_instead_of_sleeping(self):
        logs = self.r.base / "logs"
        logs.mkdir()
        out: dict = {}
        t2 = self.wt("T-2")
        t1 = self.wt("T-1")
        hz = sh(["git", "rev-parse", "HEAD"], t2).strip()
        main = sh(["git", "rev-parse", "main"], self.root).strip()
        merge.publish_candidate(self.root, 1, main, hz, ["T-2"])            # Z: slot 1 tests main + T-2
        br = sh(["git", "rev-parse", "--abbrev-ref", "HEAD"], t1).strip()
        th = threading.Thread(target=lambda: out.setdefault(
            "A", merge._run_train(self.root, self.cfg, [br], logs, "A", 0)), daemon=True)
        th.start()

        def unstick():
            while th.is_alive():
                for c in merge.candidates(self.root):
                    merge.clear_candidate(self.root, c["slot"])
                th.join(0.5)
        self.addCleanup(unstick)
        self.assertTrue(until(lambda: any(c["slot"] == 0 and c.get("on") == 1
                                          for c in merge.candidates(self.root))), "A did not stack on Z")
        x = next(c for c in merge.candidates(self.root) if c["slot"] == 0)["head"]
        merge.publish_candidate(self.root, 1, x, hz, ["T-2"], on={"slot": 0, "head": x})   # Z now waits on A
        th.join(45)
        self.assertFalse(th.is_alive(), "A slept in settle() on a wait cycle")
        self.assertEqual([merge._ticket_of(b) for b in out["A"]["merged"]], ["T-1"], out["A"])
        self.assertEqual(out["A"]["stacked_on"], [], out["A"])                 # gated alone on main
        self.assertTrue((self.root / "T-1.txt").exists())
        self.assertFalse((self.root / "T-2.txt").exists())
        self.assertEqual(len([e for e in read_events(self.root) if e["kind"] == "stack_cycle"]), 1)
        merge.clear_candidate(self.root, 1)


if __name__ == "__main__":
    unittest.main()
