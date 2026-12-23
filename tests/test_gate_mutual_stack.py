"""Two gates must never wait on each other.

Gate A (slot 0) gated on top of Z (slot 1). Z ended without landing and freed slot 1 while A's gate still ran; a
new gate B took slot 1 and stacked on A's candidate X. A's gate then ended, Z was gone, so A restacked: its own
candidate was cleared, so B's "on slot 0" no longer matched anything A tested, and A stacked on B. Both
trees were X (each ticket already in it), so each saw the other still testing X and slept in settle() for ever,
each holding a gate slot (2.5 h, until the lead killed A). A gate never stacks on one built on its own earlier
candidate.
"""
from __future__ import annotations

import threading
import unittest

from agentrykit import merge, slots
from agentrykit._ccommon import read_events
from c_helpers import sh
from test_gate_second_slot import Base, until


class TwoGatesNeverWaitOnEachOther(Base):
    def setUp(self):
        super().setUp()
        self.logs = self.r.base / "logs"
        self.logs.mkdir()

    def branch(self, w):
        return sh(["git", "rev-parse", "--abbrev-ref", "HEAD"], w).strip()

    def train(self, out, key, branches, idx):
        th = threading.Thread(target=lambda: out.setdefault(
            key, merge._run_train(self.root, self.cfg, branches, self.logs, key, idx)), daemon=True)
        th.start()
        self.addCleanup(self._unstick, th)
        return th

    def _unstick(self, th):
        """Without the fix both threads sleep in settle(): take the candidates away so they end before cleanup."""
        while th.is_alive():
            for c in merge.candidates(self.root):
                merge.clear_candidate(self.root, c["slot"])
            th.join(0.5)

    def test_a_restacked_gate_never_stacks_on_a_gate_built_on_its_own_old_candidate(self):
        out: dict = {}
        t2 = self.wt("T-2")                                          # Z's ticket, then B's
        t1 = self.wt("T-1", [("SLEEP", "4\n")])                      # any tree with T-1 gates for 4 s
        hz = sh(["git", "rev-parse", "HEAD"], t2).strip()
        main = sh(["git", "rev-parse", "main"], self.root).strip()
        merge.publish_candidate(self.root, 1, main, hz, ["T-2"])     # Z: slot 1 tests main + T-2
        a = self.train(out, "A", [self.branch(t1)], 0)
        self.assertTrue(until(lambda: any(c["slot"] == 0 for c in merge.candidates(self.root))), "A never gated")
        x = next(c for c in merge.candidates(self.root) if c["slot"] == 0)["head"]
        merge.clear_candidate(self.root, 1)                          # Z ends without landing, slot 1 is free
        b = self.train(out, "B", [self.branch(t2)], 1)               # B stacks on A's X while A still gates
        self.assertTrue(until(lambda: any(c["slot"] == 1 and c.get("base") == x
                                          for c in merge.candidates(self.root))), "B did not stack on A")
        a.join(45)
        b.join(45)
        self.assertFalse(a.is_alive() or b.is_alive(), "the two gates wait on each other (settle) for ever")
        tick = lambda r: sorted(merge._ticket_of(br) for br in r["merged"])
        self.assertEqual(tick(out["A"]), ["T-1"], out["A"])
        self.assertEqual(tick(out["B"]), ["T-2"], out["B"])
        self.assertTrue((self.root / "T-1.txt").exists() and (self.root / "T-2.txt").exists())
        self.assertEqual(merge.candidates(self.root), [])
        self.assertEqual([e["tickets"] for e in read_events(self.root) if e["kind"] == "restack"],
                         [["T-1"], ["T-2"]])                         # A off Z, B off A's X: once each

    def test_stack_candidate_skips_a_gate_on_this_gates_old_head_only(self):
        merge.publish_candidate(self.root, 1, "x0", "x1", ["T-2"], on={"slot": 0, "head": "x0"})
        self.assertIsNone(merge.stack_candidate(self.root, 0, ours={"x0"}))   # on what we tested before
        self.assertEqual(merge.stack_candidate(self.root, 0)["tickets"], ["T-2"])   # a new gate in slot 0


if __name__ == "__main__":
    unittest.main()
