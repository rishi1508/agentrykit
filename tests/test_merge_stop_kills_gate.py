"""Stopping `ak merge` mid-gate leaves no gate process.

run_cmd starts the gate in its own session, so a signal that stops ak never reached it: a
stopped merge left gate-slim + vitest holding a heavy slot for 30 minutes."""
import contextlib
import os
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

from agentrykit import merge

ROOT = Path(__file__).resolve().parents[1]


def _alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except (ProcessLookupError, PermissionError):    # macOS: "not permitted" for a group of ended, uncollected processes
        return False
    return True


def _wait_for(pred, sec: float = 10.0) -> bool:
    end = time.monotonic() + sec
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.05)
    return pred()


class StopKillsGate(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.pidf = self.tmp / "gate.pid"
        self.pgid = None

    def tearDown(self):
        if self.pgid and _alive(self.pgid):  # never leave a sleeper behind when a test fails
            with contextlib.suppress(ProcessLookupError):
                os.killpg(self.pgid, signal.SIGKILL)

    def _stop_mid_gate(self, sig: int) -> int:
        # a gate with a sleeping child, like gate-slim with vitest under it
        gate = f"echo $$ > {self.pidf}; sleep 300 & sleep 300; wait"
        code = textwrap.dedent(f"""
            from pathlib import Path
            from agentrykit import merge
            merge.run_cmd({gate!r}, Path({str(self.tmp)!r}), 10, Path({str(self.tmp / 'gate.log')!r}))
        """)
        ak = subprocess.Popen([sys.executable, "-c", code], cwd=ROOT,
                              env={**os.environ, "PYTHONPATH": str(ROOT)}, stderr=subprocess.DEVNULL)
        try:
            self.assertTrue(_wait_for(lambda: self.pidf.exists() and self.pidf.read_text().strip()))
            self.pgid = int(self.pidf.read_text())
            self.assertTrue(_wait_for(lambda: len(subprocess.run(
                ["pgrep", "-g", str(self.pgid)], capture_output=True, text=True).stdout.split()) >= 3))
            ak.send_signal(sig)
            rc = ak.wait(timeout=15)
        finally:
            if ak.poll() is None:
                ak.kill()
        self.assertTrue(_wait_for(lambda: not _alive(self.pgid), 5), "gate group still running")
        return rc

    def test_sigterm_stops_the_gate_group(self):
        self.assertEqual(self._stop_mid_gate(signal.SIGTERM), 128 + signal.SIGTERM)

    def test_sighup_stops_the_gate_group(self):
        self.assertEqual(self._stop_mid_gate(signal.SIGHUP), 128 + signal.SIGHUP)

    def test_sigint_stops_the_gate_group(self):
        self.assertNotEqual(self._stop_mid_gate(signal.SIGINT), 0)

    def test_handlers_are_restored_and_leftovers_swept(self):
        before = signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGHUP)
        # the gate exits at once but leaves a background child in its group
        rc, _ = merge.run_cmd(f"echo $$ > {self.pidf}; sleep 300 &", self.tmp, 1, self.tmp / "g.log")
        self.assertEqual(rc, 0)
        self.pgid = int(self.pidf.read_text())
        self.assertTrue(_wait_for(lambda: not _alive(self.pgid), 5))
        self.assertEqual((signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGHUP)), before)


if __name__ == "__main__":
    unittest.main()
