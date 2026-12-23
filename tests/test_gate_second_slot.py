"""A second gate slot per project when memory allows.

With limits.gate_slots = 2, a second gate of the same project starts only while free memory is at least the
heavy-job floor (limits.mem_floor_gb, or limits.mem_floor_next_gb when higher). It gates on top of the commit the
first gate is testing, and lands only after the first one settles: on top of it when the first landed exactly that,
or gated again on the real main when it did not. [home] max_gates stays the machine cap.
"""
from __future__ import annotations

import os
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import config, merge, slots, worktree
from agentrykit._ccommon import load_config, read_events
from c_helpers import TempRepo, sh

# the machine gate scheduler sees no load (slots.machine_load): a busy box's loadavg would cap two gates to 1
os.environ.setdefault("AGENTRYKIT_GATE_LOAD", "0")

# The gate sleeps for the seconds in a SLEEP file of the tree under test (0 without one, or with a FAST file): a
# test decides which gate is the slow one by committing those files.
CFG = '''
[commands]
gate = "echo run >> \\"$AK_T52_COUNT\\"; test -e FAST || sleep $(cat SLEEP 2>/dev/null || echo 0); test ! -e BROKEN"
[worktree]
dir = "../wt"
[limits]
gate_slots = 2
mem_floor_gb = 5
'''


def until(f, secs=30.0):
    end = time.monotonic() + secs
    while time.monotonic() < end:
        if f():
            return True
        time.sleep(0.05)
    return False


class Base(unittest.TestCase):
    def setUp(self):
        self.r = TempRepo(CFG)
        self.root = self.r.root
        self.cfg = load_config(self.root)
        self.count = self.r.base / "gate-runs"
        p = mock.patch.dict(os.environ, {"AK_T52_COUNT": str(self.count)})
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(self.r.cleanup)

    def wt(self, t, files=()):
        w = worktree.new(self.root, t, cfg=self.cfg)
        self.r.commit_on(w, f"{t}.txt", "x\n", msg=t)
        for name, text in files:
            self.r.commit_on(w, name, text, msg=t)
        return w

    def runs(self) -> int:
        return len(self.count.read_text().splitlines()) if self.count.exists() else 0

    def start(self, out, t, w):
        th = threading.Thread(target=lambda: out.setdefault(t, merge.merge_one(self.root, w, cfg=self.cfg)))
        th.start()
        return th

    def gating(self, n=1):
        """Wait until n gates of this project test a published candidate."""
        self.assertTrue(until(lambda: len(merge.candidates(self.root)) >= n), "no gate started")


class MemoryDecidesTheSecondSlot(Base):
    def test_the_first_gate_needs_no_floor_and_the_second_waits_for_it(self):
        with mock.patch.object(slots, "mem_available_gb", return_value=3.0):
            with slots.acquire(self.root, "gate", self.cfg, label="first", wait_max=2) as i:
                self.assertEqual(i, 0)
                with self.assertRaises(slots.NoSlot) as e:
                    with slots.acquire(self.root, "gate", self.cfg, label="second", wait_max=0.6):
                        pass
                self.assertIn("5 GB free", str(e.exception))

    def test_with_enough_free_memory_two_gates_hold_slots_at_once(self):
        with mock.patch.object(slots, "mem_available_gb", return_value=8.0):
            with slots.acquire(self.root, "gate", self.cfg, label="first", wait_max=2) as a:
                with slots.acquire(self.root, "gate", self.cfg, label="second", wait_max=2) as b:
                    self.assertEqual({a, b}, {0, 1})

    def test_the_second_gate_uses_the_higher_next_floor(self):
        self.cfg["limits"]["mem_floor_next_gb"] = 9
        with mock.patch.object(slots, "mem_available_gb", return_value=8.0):
            with slots.acquire(self.root, "gate", self.cfg, label="first", wait_max=2):
                with self.assertRaises(slots.NoSlot) as e:
                    with slots.acquire(self.root, "gate", self.cfg, label="second", wait_max=0.6):
                        pass
                self.assertIn("9 GB free", str(e.exception))

    def test_a_waiter_claimed_into_a_batch_never_takes_the_free_second_slot(self):
        t0, held = time.monotonic(), []

        def handoff():   # claimed: WAIT while the batch gates, then its result
            held.extend(slots.holders(self.root, "gate"))
            return slots.WAIT if time.monotonic() - t0 < 0.6 else {"code": 0}
        with mock.patch.object(slots, "mem_available_gb", return_value=8.0):
            with self.assertRaises(slots.HandedOff):
                with slots.acquire(self.root, "gate", self.cfg, label="claimed", wait_max=0.1, handoff=handoff):
                    pass
        self.assertEqual(held, [])

    def test_batching_stays_on_with_two_gate_slots(self):
        self.assertTrue(merge.batching(self.cfg))

    def test_docs_no_longer_say_leave_it_at_one(self):
        self.assertNotIn("leave at 1", config.SCHEMA["limits.gate_slots"].help)
        self.assertNotIn("gate_slots = 1", config.SCHEMA["merge.batch"].help)


class Stacked(Base):
    def setUp(self):
        super().setUp()
        p = mock.patch.object(slots, "mem_available_gb", return_value=16.0)
        p.start()
        self.addCleanup(p.stop)

    def test_the_second_gate_runs_beside_the_first_and_lands_on_top_of_it(self):
        out: dict = {}
        w1 = self.wt("T-1", [("SLEEP", "2\n")])
        w2 = self.wt("T-2")
        a = self.start(out, "T-1", w1)
        self.gating(1)
        b = self.start(out, "T-2", w2)
        self.gating(2)                       # both gates test at the same time
        a.join(120)
        b.join(120)
        self.assertEqual(out["T-1"].code, merge.OK, out["T-1"].message)
        self.assertEqual(out["T-2"].code, merge.OK, out["T-2"].message)
        self.assertIn("on top of T-1", out["T-2"].message)
        self.assertEqual(self.runs(), 2)                         # no second run for T-2
        log = sh(["git", "log", "--format=%s", "main"], self.root)
        self.assertLess(log.index("T-2"), log.index("T-1"))     # T-2 landed after (above) T-1
        self.assertTrue((self.root / "T-1.txt").exists() and (self.root / "T-2.txt").exists())
        self.assertEqual(merge.candidates(self.root), [])

    def test_a_second_gate_that_ends_first_waits_for_the_first_to_land(self):
        out: dict = {}
        w1 = self.wt("T-1", [("SLEEP", "3\n")])
        w2 = self.wt("T-2", [("FAST", "x\n")])
        a = self.start(out, "T-1", w1)
        self.gating(1)
        b = self.start(out, "T-2", w2)
        a.join(120)
        b.join(120)
        self.assertEqual([out[t].code for t in ("T-1", "T-2")], [merge.OK, merge.OK],
                         {t: r.message for t, r in out.items()})
        self.assertEqual(self.runs(), 2)
        heads = [e for e in read_events(self.root) if e["kind"] == "merged"]
        self.assertEqual([e["tickets"] for e in heads], [["T-1"], ["T-2"]])

    def test_a_red_first_gate_means_the_second_gates_again_on_the_real_main(self):
        out: dict = {}
        w1 = self.wt("T-1", [("SLEEP", "2\n"), ("BROKEN", "x\n")])
        w2 = self.wt("T-2")
        a = self.start(out, "T-1", w1)
        self.gating(1)
        b = self.start(out, "T-2", w2)
        a.join(120)
        b.join(120)
        self.assertEqual(out["T-1"].code, merge.RED, out["T-1"].message)
        self.assertEqual(out["T-2"].code, merge.OK, out["T-2"].message)   # T-1's red is not blamed on T-2
        self.assertEqual(self.runs(), 3)                         # T-1, T-2 on T-1, T-2 again on main
        self.assertFalse((self.root / "BROKEN").exists())
        self.assertFalse((self.root / "T-1.txt").exists())
        self.assertTrue((self.root / "T-2.txt").exists())

    def test_one_gate_slot_never_stacks(self):
        self.cfg["limits"]["gate_slots"] = 1
        out: dict = {}
        w1 = self.wt("T-1", [("SLEEP", "1\n")])
        w2 = self.wt("T-2")
        a = self.start(out, "T-1", w1)
        self.gating(1)
        b = self.start(out, "T-2", w2)
        a.join(120)
        b.join(120)
        self.assertEqual([out[t].code for t in ("T-1", "T-2")], [merge.OK, merge.OK])
        self.assertNotIn("on top of", out["T-2"].message)


class RedBaseIsNotChased(Base):
    """A train stacked on a train that goes red and bisects is rebuilt once, after that
    train is done, not once per bisect step; and it never lands between two of the bisect's landings."""
    def setUp(self):
        super().setUp()
        self.logs = self.r.base / "logs"
        self.logs.mkdir()

    def branch(self, w):
        return sh(["git", "rev-parse", "--abbrev-ref", "HEAD"], w).strip()

    def train(self, out, key, branches, idx):
        th = threading.Thread(target=lambda: out.setdefault(
            key, merge._run_train(self.root, self.cfg, branches, self.logs, key, idx)))
        th.start()
        return th

    def test_the_upper_train_is_rebuilt_on_main_once_while_the_base_bisects(self):
        out: dict = {}
        base = [self.branch(self.wt("T-1", [("SLEEP", "1\n"), ("BROKEN", "x\n")]))] + \
            [self.branch(self.wt(t)) for t in ("T-2", "T-3", "T-4")]
        upper = [self.branch(self.wt(t, [("FAST", "x\n")] if t == "T-5" else [])) for t in ("T-5", "T-6")]
        a = self.train(out, "base", base, 0)
        self.gating(1)
        b = self.train(out, "upper", upper, 1)
        a.join(120)
        b.join(120)
        tick = lambda bs: sorted(merge._ticket_of(x) for x in bs)
        self.assertEqual((tick(out["base"]["merged"]), tick(out["base"]["failed"])), (["T-2", "T-3", "T-4"], ["T-1"]))
        self.assertIsInstance(out["upper"], dict, out["upper"])
        self.assertEqual(tick(out["upper"]["merged"]), ["T-5", "T-6"], out["upper"])
        restacks = [e for e in read_events(self.root) if e["kind"] == "restack"]
        self.assertEqual([e["on"] for e in restacks], [["T-1", "T-2", "T-3", "T-4"]])   # once, not per bisect step
        self.assertEqual(out["upper"]["runs"], 2)            # on the red train, then once on the main it left
        log = sh(["git", "log", "--format=%s", "main"], self.root)
        self.assertLess(log.index("T-5"), min(log.index(t) for t in ("T-2", "T-3", "T-4")))   # landed above them
        self.assertFalse((self.root / "BROKEN").exists())

    def test_a_gate_starting_while_another_bisects_waits_instead_of_stacking_on_a_half(self):
        out: dict = {}
        base = [self.branch(self.wt("T-1", [("SLEEP", "1\n"), ("BROKEN", "x\n")]))] + \
            [self.branch(self.wt(t)) for t in ("T-2", "T-3", "T-4")]
        upper = [self.branch(self.wt("T-5", [("FAST", "x\n")]))]
        a = self.train(out, "base", base, 0)
        self.assertTrue(until(lambda: any(c.get("red") for c in merge.candidates(self.root))), "no bisect")
        b = self.train(out, "upper", upper, 1)
        a.join(120)
        b.join(120)
        self.assertEqual(sorted(merge._ticket_of(x) for x in out["base"]["merged"]), ["T-2", "T-3", "T-4"])
        self.assertEqual(out["upper"]["stacked_on"], [])
        self.assertEqual(out["upper"]["runs"], 1)
        self.assertEqual([e for e in read_events(self.root) if e["kind"] == "restack"], [])


class StackOnTheGateThatOutlivedItsBase(Base):
    """A was stacked on B in slot 0; B landed exactly that, so A now gates on main. C then
    took slot 0, and A's candidate still said "on slot 0", so C took A for a gate stacked on itself, gated on
    main beside A, landed first, and A (an 80-minute train) restarted. C must stack on A instead."""
    branch, train = RedBaseIsNotChased.branch, RedBaseIsNotChased.train

    def setUp(self):
        super().setUp()
        self.logs = self.r.base / "logs"
        self.logs.mkdir()

    def test_a_gate_in_the_freed_slot_stacks_on_the_gate_that_was_stacked_on_it(self):
        out: dict = {}
        self.r.commit_on(self.root, "SLEEP", "1\n", msg="gates take 1s")   # A's T-2 makes it 4s
        b = self.train(out, "B", [self.branch(self.wt("T-1"))], 0)
        self.gating(1)
        a = self.train(out, "A", [self.branch(self.wt(t, [("SLEEP", "4\n")] if t == "T-2" else []))
                                  for t in ("T-2", "T-3")], 1)
        self.gating(2)
        b.join(120)
        self.assertEqual([merge._ticket_of(x) for x in out["B"]["merged"]], ["T-1"])
        self.assertTrue(a.is_alive(), "A should still be gating")
        c = self.train(out, "C", [self.branch(self.wt("T-4", [("FAST", "x\n")]))], 0)   # B's freed slot
        a.join(120)
        c.join(120)
        self.assertEqual(out["A"]["stacked_on"], ["T-1"])
        self.assertEqual(out["A"]["runs"], 1, out["A"])                 # A never restarted
        self.assertEqual(out["C"]["stacked_on"], ["T-2", "T-3"], out["C"])
        self.assertEqual(out["C"]["runs"], 1, out["C"])                 # its run on A stays valid
        self.assertEqual([e for e in read_events(self.root) if e["kind"] == "restack"], [])
        log = sh(["git", "log", "--format=%s", "main"], self.root)
        self.assertLess(log.index("T-4"), min(log.index(t) for t in ("T-2", "T-3")))   # C landed above A
        self.assertEqual(merge.candidates(self.root), [])

    def test_a_gate_stacked_on_us_is_still_not_a_base_for_us(self):
        merge.publish_candidate(self.root, 0, "m", "h0", ["T-1"])
        merge.publish_candidate(self.root, 1, "h0", "h1", ["T-2"], on={"slot": 0, "head": "h0"})
        self.assertIsNone(merge.stack_candidate(self.root, 0))           # T-2 is on us: never under us
        merge.clear_candidate(self.root, 0)
        self.assertEqual(merge.stack_candidate(self.root, 0)["tickets"], ["T-2"])   # slot 0 is a new gate now
        merge.publish_candidate(self.root, 1, "h0", "h1", ["T-2"], on={"slot": 0, "head": "h0"}, red=True)
        with mock.patch.object(merge.time, "sleep", side_effect=RuntimeError("waited")):
            with self.assertRaises(RuntimeError):                       # still: red is waited for
                merge.wait_red(self.root, 0)

    def test_slot_status_shows_the_current_run_and_its_restacks(self):
        with slots.acquire(self.root, "gate", self.cfg, label="train T-2", wait_max=2) as i:
            merge.publish_candidate(self.root, i, "m", "h", ["T-2"], restacks=2)
            text = "\n".join(slots.status_lines(slots.status(self.root, self.cfg)))
        self.assertIn(f"slot {i}: pid {os.getpid()} 0m (this run 0m, restacked 2x)", text)


if __name__ == "__main__":
    unittest.main()
