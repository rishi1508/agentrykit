"""The gate command gets AK_GATE_WORKERS, a test-worker count from the cores and the free memory, so a gate
script can run `pytest -n "${AK_GATE_WORKERS:-2}"` instead of a hard-coded -n 2."""
import contextlib
import os
import unittest
from unittest import mock

from agentrykit import merge, slots
from agentrykit._ccommon import load_config
from c_helpers import TempRepo

# the machine gate scheduler sees no load (slots.machine_load): a busy box's loadavg would cap two gates to 1
os.environ.setdefault("AGENTRYKIT_GATE_LOAD", "0")


def W(cores, mem, **limits):
    return merge.gate_workers({"limits": limits}, cores=cores, mem_gb=mem)


class GateWorkersTest(unittest.TestCase):
    def test_half_the_cores_capped_at_four(self):
        self.assertEqual(W(16, 64), 4)
        self.assertEqual(W(6, 64), 3)
        self.assertEqual(W(2, 64), 1)
        self.assertEqual(W(1, 64), 1)

    def test_free_memory_lowers_it(self):
        self.assertEqual(W(16, 5.9), 2)      # 2 GB a worker by default
        self.assertEqual(W(16, 1.0), 1)      # never below 1

    def test_unknown_memory_keeps_the_old_two(self):
        self.assertEqual(W(16, None), 2)
        self.assertEqual(W(2, None), 1)

    def test_limits_tune_it(self):
        self.assertEqual(W(32, 64, gate_workers=8), 8)
        self.assertEqual(W(32, 64, gate_workers=8, gate_worker_gb=16), 4)
        self.assertEqual(W(16, 64, gate_workers=1), 1)

    def test_gate_command_gets_the_count(self):
        r = TempRepo('[worktree]\ndir = "../wt"\n')
        self.addCleanup(r.cleanup)
        out = r.root / "env.txt"
        with mock.patch.object(slots, "machine_gate", lambda *a, **k: contextlib.nullcontext()), \
                mock.patch.object(merge, "gate_workers", lambda cfg: 3):
            rc, _ = merge.gate_run(load_config(r.root), r.root, f'echo "$AK_GATE_WORKERS" > {out}', r.root, 1,
                                   r.root / "logs" / "g.log")
        self.assertEqual(rc, 0)
        self.assertEqual(out.read_text().strip(), "3")


if __name__ == "__main__":
    unittest.main()
