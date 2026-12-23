"""A gate that times out is interrupted first (SIGINT, then the kill), so pytest names the test that hung and
prints its summary; the log and the timeout message carry those ids. A ticket a gate timed out on stays out of
other tickets' batches for merge.timeout_cooloff_min."""
from __future__ import annotations

import importlib.util
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import merge
from agentrykit._ccommon import log_event
from test_gate_load import Base

HANG = """import time

def test_ok():
    pass

def test_hang():
    open("hanging", "w").close(); time.sleep(600)

def test_after():
    pass
"""


class InterruptNamesTheHungTest(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        (self.d / "test_h.py").write_text(HANG)
        t0 = time.monotonic()

        def clock() -> float:
            """Stands still until test_hang runs (5 min at most): a busy machine is slow to get there."""
            now = time.monotonic()
            return now if (self.d / "hanging").exists() or now - t0 > 300 else t0 - 60

        for p in (mock.patch.object(merge, "INTERRUPT_GRACE", 60.0),
                  mock.patch.object(merge, "time", mock.Mock(wraps=time, monotonic=clock))):
            p.start()
            self.addCleanup(p.stop)

    def run_gate(self, args: str) -> tuple[int, str, str]:
        log = self.d / "gate.log"
        rc, tail = merge.run_cmd(f"{sys.executable} -m pytest -p no:cacheprovider {args} test_h.py", self.d,
                                 0.02, log)
        return rc, tail, log.read_text()

    def test_plain_pytest_names_where_it_hung_and_keeps_its_summary(self):
        rc, tail, text = self.run_gate("-q")
        self.assertTrue(merge.timed_out(rc, tail), text[-2000:])
        self.assertIn("KeyboardInterrupt", text)
        self.assertIn("1 passed", text)                                  # pytest's summary was saved
        self.assertRegex(text, r"\[ak\] running at the stop: \S*test_h\.py:7")
        self.assertTrue(text.rstrip().endswith("[ak] timed out after 0.02 min"))
        msg = merge.timeout_message(0.02, self.d / "gate.log")
        self.assertIn("running at the stop:", msg)
        self.assertIn("test_h.py:7", msg)
        self.assertIn("no test failure seen", msg)

    @unittest.skipUnless(importlib.util.find_spec("xdist"), "pytest-xdist not installed")
    def test_xdist_names_the_test_id_and_its_crash_report_is_not_a_failure(self):
        rc, tail, text = self.run_gate("-q -n 2")
        self.assertTrue(merge.timed_out(rc, tail), text[-2000:])
        self.assertIn("[ak] running at the stop: test_h.py::test_hang", text)
        msg = merge.timeout_message(0.02, self.d / "gate.log")
        self.assertIn("test_h.py::test_hang", msg)
        self.assertIn("no test failure seen", msg)                     # "FAILED ... crashed" came after the stop


class RunningTests(unittest.TestCase):
    def test_verbose_ids_started_without_an_outcome(self):
        text = ("tests/a.py::test_one PASSED  [ 10%]\n"
                "tests/a.py::test_two \n"
                "tests/b.py::test_x \n"
                "[gw0] [ 20%] PASSED tests/b.py::test_x \n"
                f"\n{merge.STOP_MARK} 60 min: interrupting\n")
        self.assertEqual(merge.running_tests(text), ["tests/a.py::test_two"])

    def test_library_frames_are_not_tests(self):
        text = f"{merge.STOP_MARK} 1 min\n/usr/lib/python3.12/threading.py:359: KeyboardInterrupt\n"
        self.assertEqual(merge.running_tests(text), [])

    def test_a_failure_before_the_stop_still_counts(self):
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "g.log"
            log.write_text(f"FAILED tests/a.py::t\n{merge.STOP_MARK} 1 min\n[ak] timed out after 1 min\n")
            msg = merge.timeout_message(1, log)
        self.assertIn("the log shows a test failure before the stop", msg)
        self.assertIn("the log names no running test", msg)


class CoolOff(Base):
    def test_a_ticket_that_timed_out_lately_is_not_taken_into_a_batch(self):
        log_event(self.root, "gate_timeout", tickets=["T-2"], train=True)
        ws = [self.wt(t) for t in ("T-1", "T-2", "T-3")]
        out = self.queue_up(["T-1", "T-2", "T-3"], ws)
        self.assertTrue(all(out[t].code == merge.OK for t in out), {t: r.message for t, r in out.items()})
        self.assertIn("landed in a batch with T-1", out["T-3"].message)
        self.assertNotIn("batch", out["T-2"].message)
        self.assertEqual(self.runs(), 2)                         # T-1 + T-3, then T-2 alone

    def test_its_own_merge_gates_it_alone(self):
        log_event(self.root, "gate_timeout", tickets=["T-1"])
        ws = [self.wt(t) for t in ("T-1", "T-2", "T-3")]
        out = self.queue_up(["T-1", "T-2", "T-3"], ws)
        self.assertTrue(all(out[t].code == merge.OK for t in out), {t: r.message for t, r in out.items()})
        self.assertNotIn("batch", out["T-1"].message)
        self.assertIn("landed in a batch with T-2", out["T-3"].message)
        self.assertEqual(self.runs(), 2)

    def test_zero_turns_it_off(self):
        log_event(self.root, "gate_timeout", tickets=["T-2"])
        self.assertEqual(merge.timed_out_lately(self.root, self.cfg), {"T-2"})
        self.cfg.setdefault("merge", {})["timeout_cooloff_min"] = 0
        self.assertEqual(merge.timed_out_lately(self.root, self.cfg), set())

    queue_up = __import__("test_gate_load").Batch.queue_up


if __name__ == "__main__":
    unittest.main()
