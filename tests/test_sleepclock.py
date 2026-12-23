"""No stuck/silent/waiting age counts the time the laptop was asleep."""
from __future__ import annotations

import time
import unittest
from pathlib import Path
from unittest import mock

import pytest

from agentrykit import sleepclock as SC

BOOT = 1_700_000_000.0
REAL_CLOCKS = SC._read_clocks


@pytest.fixture(autouse=True)
def _same_boot():
    """The machine running this may have booted a minute ago (CI): its own clocks would add a power-off nap."""
    with clocks(0.0):
        yield


def clocks(total: float, boot_at: float = BOOT):
    return mock.patch.object(SC, "_read_clocks", return_value=(total, boot_at))


def nap(start: float, end: float, total_before: float = 0.0) -> None:
    """Record a nap the way a live machine shows one: a sample before it, the suspend count grown after it."""
    with clocks(total_before):
        SC.naps(now=start)
    with clocks(total_before + end - start):
        SC.naps(now=end)


class SleepClock(unittest.TestCase):
    def test_a_suspend_is_left_out_of_an_age(self):
        t = time.time() - 6 * 3600
        nap(t, t + 3 * 3600 + 18 * 60)               # 11:50-15:08
        end = t + 3 * 3600 + 18 * 60
        self.assertEqual(SC.naps(), [(t, end)])
        # a slot taken 10 min before the lid closed, asked at 15:09: 11 min, not 3h29m
        self.assertAlmostEqual(SC.awake(t - 600, end + 60), 660)
        self.assertAlmostEqual(SC.slept(t - 600, end + 60), end - t)
        # an age that does not span the nap is untouched; one that starts inside it counts from the wake
        self.assertAlmostEqual(SC.awake(end + 10, end + 70), 60)
        self.assertAlmostEqual(SC.awake(t - 100, t - 40), 60)
        self.assertAlmostEqual(SC.awake(t + 3600, end + 60), 60)

    def test_first_sample_is_a_baseline_and_a_reboot_starts_a_new_one(self):
        t = time.time() - 6 * 3600
        with clocks(5000):                            # this boot slept before agentrykit ever looked: unknown when
            self.assertEqual(SC.naps(now=t), [])
        with clocks(5002):                            # clock noise is not a nap
            self.assertEqual(SC.naps(now=t + 60), [])
        with clocks(10, boot_at=BOOT + 86400):        # a new boot: its count restarts, no nap
            self.assertEqual(SC.naps(now=t + 120), [])
        with clocks(610, boot_at=BOOT + 86400):
            self.assertEqual(SC.naps(now=t + 900), [(t + 300, t + 900)])

    def test_power_off_between_boots_is_a_nap(self):
        """'NOMERGE 4172 min' counted a 61 h power-off as no-merge time."""
        t = time.time() - 70 * 3600
        with clocks(0, boot_at=t - 3600):
            self.assertEqual(SC.naps(now=t), [])                     # last tick of the old boot at t
            SC.naps(now=t + 30)                                      # (within a minute: not rewritten)
        on = t + 61 * 3600                                           # powered on 61 h later
        with clocks(0, boot_at=on):
            self.assertEqual(SC.naps(now=on + 300), [(t, on)])
            self.assertEqual(SC.naps(now=on + 400), [(t, on)])       # once
        self.assertAlmostEqual(SC.awake(t - 600, on + 300), 900)

    def test_no_clocks_no_naps(self):
        with mock.patch.object(SC, "_read_clocks", return_value=None):
            self.assertEqual(SC.naps(), [])
            self.assertEqual(SC.awake(100.0, 400.0), 300.0)

    def test_real_clocks(self):
        got = REAL_CLOCKS()
        if got is not None:
            self.assertGreaterEqual(got[0], 0.0)
        self.assertIsInstance(SC.naps(), list)


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------- the alerts age by it

def test_slot_held_and_waited_leave_out_the_nap(tmp_path):
    import json
    import os

    from agentrykit import slots
    now = time.time()
    nap(now - 3 * 3600, now - 60)                     # asleep 3h, woke a minute ago
    (tmp_path / "slot-1.json").write_text(json.dumps({"pid": os.getpid(), "since_epoch": now - 3 * 3600 - 600}))
    [h] = slots._holders(tmp_path)
    assert 600 <= h["held_sec"] <= 720                # 11 min, not "gate slot stuck 191m"


def test_gate_log_quiet_while_asleep_is_not_a_hung_gate(tmp_path, monkeypatch):
    import os

    from agentrykit import watchdogs as WD
    monkeypatch.setenv("AGENTRYKIT_STATE_DIR", str(tmp_path / "state"))
    root = tmp_path / "proj"
    root.mkdir()
    logs = WD.state_dir(root) / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    now = time.time()
    log = logs / "gate-merge-T-1-1.log"
    log.write_text("vitest running")
    os.utime(log, (now - 3 * 3600 - 60, now - 3 * 3600 - 60))   # last line a minute before the lid closed
    h = {"pid": 0, "since_epoch": now - 4 * 3600}
    assert not WD.gate_holder_busy(root, h, quiet_s=600)          # no nap known: quiet 3h, hung
    nap(now - 3 * 3600, now - 60)
    assert WD.gate_holder_busy(root, h, quiet_s=600)              # 2 min awake since its last line: working


def test_a_ticket_is_not_silent_for_the_time_the_laptop_slept():
    import datetime as dt
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from c_helpers import TempRepo

    from agentrykit import watcher as W
    from agentrykit._ccommon import load_config
    r = TempRepo('[schedule]\nquiet_hours = ""\n')
    try:
        cfg = load_config(r.root)
        cfg.setdefault("lead", {})["notify"] = "outbox"
        t0 = dt.datetime.fromtimestamp(time.time() - 4 * 3600, dt.timezone.utc)
        tk = [{"id": "T-311", "status": "in-progress", "updated": t0.isoformat(), "notes": []}]

        def once(at):
            return W.run_once(r.root, cfg, at=at, tickets=tk, slots_st={}, mem_gb=None, spend_usd=None,
                              daily_line=None)
        once(t0)
        nap(t0.timestamp() + 600, t0.timestamp() + 600 + 3 * 3600)     # worked 10 min, slept 3h
        assert once(t0 + dt.timedelta(hours=3, minutes=20)) is None   # 20 min awake: not "silent 3h"
        msg = once(t0 + dt.timedelta(hours=6, minutes=1))             # 3h01m awake: silent
        assert msg and "T-311 silent 3h" in msg
    finally:
        r.cleanup()


def test_nomerge_leaves_out_a_power_off():
    """A merge 10 min before a 61 h power-off, asked 5 min after boot: not 'no merge for 3670 min'."""
    from agentrykit import watchdogs as WD
    import datetime as dt
    t = time.time() - 70 * 3600
    on = t + 61 * 3600
    with clocks(0, boot_at=t - 3600):
        SC.naps(now=t)
    with clocks(0, boot_at=on):
        SC.naps(now=on)
        iso = dt.datetime.fromtimestamp(t - 600, dt.timezone.utc).isoformat()
        got = WD.idle_findings(Path("/nonexistent"), {}, {}, now=on + 300, slots_st={}, paused=False,
                               tickets=[{"id": "T-1", "role": "developer", "status": "in-progress"}],
                               events=[{"kind": "merged", "ts": iso}], gate_running=False, main_at=None)
    assert [k for k, _ in got] == []
