"""A gate's own heavy/browser job goes to the front of that kind's queue, ahead of jobs queued before it."""
import contextlib
import json
import os
import time
import unittest
from unittest import mock

from agentrykit import merge, slots
from agentrykit._ccommon import load_config
from c_helpers import TempRepo

# the machine gate scheduler sees no load (slots.machine_load): a busy box's loadavg would cap two gates to 1
os.environ.setdefault("AGENTRYKIT_GATE_LOAD", "0")

CFG = '''
[limits]
heavy_slots = 1
mem_floor_gb = 0      # T-85: the machine's free RAM must not decide who gets the slot
[worktree]
dir = "../wt"
'''


class GateFirstTest(unittest.TestCase):
    def setUp(self):
        self.r = TempRepo(CFG)
        self.root = self.r.root
        self.cfg = load_config(self.root)

    def tearDown(self):
        self.r.cleanup()

    def note(self, name, **kw):
        q = slots._kind_dir(self.root, "heavy") / "queue"
        (q / name).write_text(json.dumps({"pid": os.getpid(), "priority": 0, "ts": time.time(), **kw}))
        return q / name

    def test_gate_waiter_sorts_ahead_of_earlier_and_higher_priority_jobs(self):
        e2e = self.note("1-e2e.q", ts=1.0, label="e2e")
        rig = self.note("2-rig.q", ts=2.0, priority=5, label="qa rig")
        gate = self.note("3-gate.q", ts=3.0, gate=True, label="gate tests")
        order = [e[3] for e in slots._queue_entries(gate.parent)]
        self.assertEqual(order, [gate, rig, e2e])

    def test_acquire_marks_a_waiter_inside_a_gate(self):
        seen = {}

        def look():
            seen["q"] = slots.queued(self.root, "heavy")
            return None
        with mock.patch.dict(os.environ, {"AK_GATE": "1"}), \
                slots.acquire(self.root, "heavy", self.cfg, handoff=look):
            pass
        self.assertTrue(seen["q"][0]["gate"])
        with mock.patch.dict(os.environ, {"AK_GATE": ""}), slots.acquire(self.root, "heavy", self.cfg, handoff=look):
            pass
        self.assertNotIn("gate", seen["q"][0])

    def test_gate_waiter_takes_the_freed_slot_before_an_earlier_waiter(self):
        self.note("1-e2e.q", ts=1.0, label="e2e")       # queued long before, a live pid
        with mock.patch.dict(os.environ, {"AK_GATE": "1"}):
            rc = slots.run_in_slot(self.root, "heavy", "true", cfg=self.cfg, wait_max=2)
        self.assertEqual(rc, 0)
        with mock.patch.dict(os.environ, {"AK_GATE": ""}):     # not inherited from the gate running the suite
            self.assertEqual(slots.run_in_slot(self.root, "heavy", "true", cfg=self.cfg, wait_max=0.6), 125)

    def test_gate_command_runs_with_ak_gate(self):
        out = self.root / "env.txt"
        with mock.patch.object(slots, "machine_gate", lambda *a, **k: contextlib.nullcontext()):
            rc, _ = merge.gate_run(self.cfg, self.root, f'echo "$AK_GATE" > {out}', self.root, 1,
                                   self.root / "logs" / "g.log")
        self.assertEqual(rc, 0)
        self.assertEqual(out.read_text().strip(), "1")


if __name__ == "__main__":
    unittest.main()
