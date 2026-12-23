"""The gate command gets AK_GATE_BASE, the commit the tree under test was built on, so a gate script that picks
tests from `git diff "$AK_GATE_BASE"...HEAD` sees only the tickets it gates: a gate stacked on another gate
was built on that gate's commit, and diffing against main named the tickets below too
(67 test files selected where the ticket's own diff needs 12)."""
from __future__ import annotations

import os
import threading
import time
import unittest
from unittest import mock

from agentrykit import merge, slots, worktree
from agentrykit._ccommon import load_config
from c_helpers import TempRepo, sh

CFG = '''
[commands]
gate = "git diff --name-only \\"$AK_GATE_BASE\\"...HEAD | tr '\\\\n' ' ' >> \\"$AK_T71_OUT\\"; echo >> \\"$AK_T71_OUT\\"; test -e FAST || sleep $(cat SLEEP 2>/dev/null || echo 0)"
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


class GateBase(unittest.TestCase):
    def setUp(self):
        self.r = TempRepo(CFG)
        self.addCleanup(self.r.cleanup)
        self.root = self.r.root
        self.cfg = load_config(self.root)
        self.out = self.r.base / "diffs"
        for p in (mock.patch.dict(os.environ, {"AK_T71_OUT": str(self.out)}),
                  mock.patch.object(slots, "mem_available_gb", return_value=16.0)):
            p.start()
            self.addCleanup(p.stop)

    def wt(self, t, files=()):
        w = worktree.new(self.root, t, cfg=self.cfg)
        self.r.commit_on(w, f"{t}.txt", "x\n", msg=t)
        for name, text in files:
            self.r.commit_on(w, name, text, msg=t)
        return w

    def diffs(self) -> list[str]:
        return [ln.strip() for ln in self.out.read_text().splitlines()] if self.out.exists() else []

    def test_a_gate_sees_its_own_ticket(self):
        res = merge.merge_one(self.root, self.wt("T-1"), cfg=self.cfg)
        self.assertEqual(res.code, merge.OK, res.message)
        self.assertEqual(self.diffs(), ["T-1.txt"])

    def test_a_stacked_gate_sees_only_its_own_tickets(self):
        out: dict = {}
        w1 = self.wt("T-1", [("SLEEP", "2\n")])
        w2 = self.wt("T-2", [("FAST", "x\n")])
        a = threading.Thread(target=lambda: out.setdefault("T-1", merge.merge_one(self.root, w1, cfg=self.cfg)))
        a.start()
        self.assertTrue(until(lambda: len(merge.candidates(self.root)) >= 1), "no gate started")
        b = threading.Thread(target=lambda: out.setdefault("T-2", merge.merge_one(self.root, w2, cfg=self.cfg)))
        b.start()
        a.join(120)
        b.join(120)
        self.assertEqual([out[t].code for t in ("T-1", "T-2")], [merge.OK, merge.OK],
                         {t: r.message for t, r in out.items()})
        self.assertIn("on top of T-1", out["T-2"].message)
        self.assertEqual(sorted(self.diffs()), ["FAST T-2.txt", "SLEEP T-1.txt"])


if __name__ == "__main__":
    unittest.main()
