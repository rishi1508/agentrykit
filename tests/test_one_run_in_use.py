"""`[home] one_run_in_use_min`: while somebody uses the computer, one test run at a time in all; nice 19."""
from __future__ import annotations

import subprocess
from unittest import mock

from agentrykit import registry, slots
from test_nightly import ShortLane as _Lane
from test_one_heavy_run import until


class InUse(_Lane):
    on, idle = 2, 0.0

    def setUp(self):
        super().setUp()
        real = registry.home_value
        for p in (mock.patch.object(registry, "home_value", lambda k: 15 if k == "one_run_in_use_min" else real(k)),
                  mock.patch.object(slots, "idle_sec", lambda: self.idle)):
            p.start()
            self.addCleanup(p.stop)

    def beside(self, f, *a):
        """Whether the run `f` starts while a heavy one of project a goes."""
        big = self.spawn(self.job, self.a, "big", 4)
        self.assertTrue(until(lambda: "+big" in self.lines()))
        t = self.spawn(f, *a)
        t.join(20)
        big.join(20)
        x = self.lines()
        self.assertEqual(len(x), 4, x)
        return x.index("-big") > 1

    def test_in_use_a_short_run_waits_for_the_heavy_one(self):
        self.assertFalse(self.beside(self.short, self.b, "small"))

    def test_in_use_a_second_heavy_run_waits_too(self):
        self.assertFalse(self.beside(self.job, self.b, "second"))

    def test_not_known_counts_as_in_use(self):
        self.idle = None
        self.assertFalse(self.beside(self.job, self.b, "second"))

    def test_untouched_for_15_minutes_two_go(self):
        self.idle = 901.0
        self.assertTrue(self.beside(self.job, self.b, "second"))

    def test_the_two_that_go_when_he_comes_back_are_not_stopped_and_the_next_waits_in_order(self):
        self.idle = 901.0
        ts = []
        for r, n in ((self.a, "x"), (self.b, "y")):     # one after the other: the two repos of a test share a state folder
            ts.append(self.spawn(self.job, r, n, 6))
            self.assertTrue(until(lambda: f"+{n}" in self.lines()))
        self.idle = 1.0
        for n in ("p", "q"):
            ts.append(self.spawn(self.job, self.a, n, 0.2))
            self.waiting(1 if n == "p" else 2)
        [t.join(20) for t in ts]
        self.assertEqual((sorted(self.lines()[2:4]), self.lines()[4:]), (["-x", "-y"], ["+p", "-p", "+q", "-q"]))


for _n in [n for n in dir(_Lane) if n.startswith("test_")]:     # its own tests run in test_nightly
    setattr(InUse, _n, None)
del _Lane


def test_a_slots_command_runs_at_nice_19(tmp_path, monkeypatch):
    monkeypatch.delenv("AK_GATE", raising=False)
    from c_helpers import TempRepo
    r = TempRepo()
    try:
        # the value comes just after the start: look until it is there, at most 20 seconds
        slots.run_in_slot(r.root, "browser", f"for i in $(seq 100); do ps -o nice= -p $$ > {tmp_path}/n; "
                          f"grep -q 19 {tmp_path}/n && break; sleep 0.2; done", cfg={})
        assert (tmp_path / "n").read_text().strip() == "19"
    finally:
        r.cleanup()


def test_idle_time_is_read_from_gnome():
    for out, want in (("(uint64 9540,)\n", 9.54), ("", None)):
        with mock.patch.object(slots, "_touched", (float("-inf"), None)), mock.patch.object(
                slots.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, out, "")):
            assert slots.idle_sec() == want
