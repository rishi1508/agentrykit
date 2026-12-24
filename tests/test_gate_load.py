"""Gates under load. A timeout is its own result (not a red gate); queue time never counts against
commands.gate_timeout_min; queued merges of one project go through one gate together; at most [home] max_gates
gates run on the machine at once; gates and workers' tests get fairer nice values; the cockpit tick and the
Status tab stay cheap."""
from __future__ import annotations

import os
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import cockpitbar as CB
from agentrykit import config, maincheck, merge, registry, roles, slots, statustab, worktree
from agentrykit._ccommon import load_config, read_events
from c_helpers import TempRepo, sh

# the machine gate scheduler sees no load (slots.machine_load): a busy box's loadavg would cap two gates to 1
os.environ.setdefault("AGENTRYKIT_GATE_LOAD", "0")

CFG = '''
[commands]
gate = "echo run >> \\"$AK_T21_COUNT\\"; sleep \\"${AK_T21_SLEEP:-0}\\"; test ! -e BROKEN"
[worktree]
dir = "../wt"
'''


def until(f, secs=20.0):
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
        p = mock.patch.dict(os.environ, {"AK_T21_COUNT": str(self.count)})
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(self.r.cleanup)

    def wt(self, t, name="", text="x\n"):
        w = worktree.new(self.root, t, cfg=self.cfg)
        self.r.commit_on(w, name or f"{t}.txt", text)
        return w

    def runs(self) -> int:
        return len(self.count.read_text().splitlines()) if self.count.exists() else 0

    def kinds(self):
        return [e["kind"] for e in read_events(self.root)]

    def slow(self, timeout_min=0.02, sleep="30"):
        self.cfg["commands"]["gate_timeout_min"] = timeout_min
        p = mock.patch.dict(os.environ, {"AK_T21_SLEEP": sleep})
        p.start()
        self.addCleanup(p.stop)


# ---------------------------------------------------------------- 1. a timeout is its own result

class TimeoutIsItsOwnResult(Base):
    def test_a_single_merge_that_times_out_says_so_and_is_not_red(self):
        self.slow()
        w = self.wt("T-1")
        main0 = sh("git rev-parse main", self.root)
        res = merge.merge_one(self.root, w, cfg=self.cfg)
        self.assertEqual(res.code, merge.TIMEOUT, res.message)
        self.assertEqual(merge.TIMEOUT, 6)
        self.assertEqual(merge.CODE_NAMES[merge.TIMEOUT], "TIMEOUT")
        self.assertIn("gate timed out after", res.message)
        self.assertIn("no test failure seen", res.message)
        self.assertIn("load", res.message)
        self.assertIn("Not a failed gate", res.message)
        self.assertIn("don't re-run the tests", res.message)
        self.assertEqual(sh("git rev-parse main", self.root), main0)
        self.assertIn("gate_timeout", self.kinds())
        self.assertNotIn("gate_failed", self.kinds())          # the watcher's "gate red" streak never sees it
        self.assertIsNone(merge.red_gate_log(self.root))
        log = (self.r.state / "logs" / "merge-results.log").read_text()
        self.assertIn("T-1: TIMEOUT", log)

    def test_the_cli_exit_code_is_6_and_documented(self):
        self.slow()
        self.wt("T-2")
        from agentrykit.cli import main
        cwd = os.getcwd()
        try:
            os.chdir(self.root)
            with mock.patch.object(merge, "load_config", return_value=self.cfg):   # the file's timeout is whole minutes
                self.assertEqual(main(["merge", "--ticket", "T-2"]), merge.TIMEOUT)
        finally:
            os.chdir(cwd)
        self.assertIn("6 gate timed out", merge.__doc__)

    def test_a_train_that_times_out_stops_and_does_not_bisect(self):
        self.slow()
        for t in ("T-3", "T-4"):
            self.wt(t)
        res = merge.merge_train(self.root, ["T-3", "T-4"], cfg=self.cfg)
        self.assertEqual(res.code, merge.TIMEOUT, res.message)
        self.assertEqual(self.runs(), 1)                         # no bisect on a timeout: that only adds load
        self.assertEqual(res.merged, [])
        self.assertIn("timed out", res.message)
        self.assertNotIn("gate_failed", self.kinds())

    def test_land_train_halts_on_a_timeout(self):
        tried = []

        def try_set(bs):
            tried.append(list(bs))
            return "timeout", []
        timed: list[str] = []
        merged, failed, conf, runs = merge.land_train(["a", "b", "c"], try_set=try_set, commit=lambda: None,
                                                      timed_out=timed)
        self.assertEqual((merged, failed, conf, runs), ([], [], [], 1))
        self.assertEqual(timed, ["a", "b", "c"])
        self.assertEqual(tried, [["a", "b", "c"]])

    def test_the_main_check_reports_a_timeout_not_red(self):
        self.cfg["commands"]["main_check"] = "sleep 30"
        self.cfg["commands"]["gate_timeout_min"] = 0.02
        r = maincheck.check_now(self.root, self.cfg)
        self.assertEqual(r["result"], "timeout")
        self.assertNotIn("main_check_red", self.kinds())
        self.assertIn("main_check_timeout", self.kinds())
        self.assertIn("timed out", maincheck.status_line(self.root))


# ---------------------------------------------------------------- 2. queue time never counts

class QueueTimeNeverCounts(Base):
    def test_waiting_for_the_project_gate_slot_is_not_gate_time(self):
        self.slow(timeout_min=0.04, sleep="0.5")          # 2.4 s for the gate itself
        w = self.wt("T-5")
        out = {}
        with slots.acquire(self.root, "gate", self.cfg, label="someone else"):
            t = threading.Thread(target=lambda: out.setdefault("r", merge.merge_one(self.root, w, cfg=self.cfg)))
            t.start()
            time.sleep(3.5)                               # longer than the gate's whole timeout
        t.join(60)
        self.assertEqual(out["r"].code, merge.OK, out["r"].message)

    def test_waiting_for_a_machine_gate_slot_is_not_gate_time(self):
        registry.set_home("max_gates", "1")
        self.slow(timeout_min=0.04, sleep="0.5")
        w = self.wt("T-6")
        out = {}
        with slots.machine_gate("another project"):
            t = threading.Thread(target=lambda: out.setdefault("r", merge.merge_one(self.root, w, cfg=self.cfg)))
            t.start()
            self.assertTrue(until(lambda: slots.machine_status()["waiting"]))
            time.sleep(3.0)
        t.join(60)
        self.assertEqual(out["r"].code, merge.OK, out["r"].message)

    def test_wait_max_is_worded_as_queue_time(self):
        import argparse
        sub = argparse.ArgumentParser().add_subparsers()
        merge.register(sub)
        h = sub.choices["merge"].format_help()
        self.assertIn("queue", h)
        self.assertIn("gate_timeout_min", h)


# ---------------------------------------------------------------- 3. queued merges go through one gate together

class Batch(Base):
    def queue_up(self, tickets, workdirs):
        """The gate slot is busy; each ticket's ak merge queues behind it in order; then the slot frees."""
        out: dict = {}
        threads = []
        qdir = self.r.state / "slots" / "gate" / "queue"
        with slots.acquire(self.root, "gate", self.cfg, label="someone else"):
            for i, (t, w) in enumerate(zip(tickets, workdirs)):
                th = threading.Thread(target=lambda t=t, w=w: out.setdefault(t, merge.merge_one(self.root, w,
                                                                                                cfg=self.cfg)))
                th.start()
                threads.append(th)
                self.assertTrue(until(lambda: len(slots._queue_entries(qdir)) == i + 1))
        for th in threads:
            th.join(120)
        return out

    def test_a_waiter_is_in_the_queue_while_its_note_is_rewritten(self):
        seen, real = [], os.replace

        def replace(a, b):
            if str(b).endswith(".q"):
                seen.append([e["label"] for e in slots.queued(self.root, "gate")])
            return real(a, b)

        def wait():
            with slots.acquire(self.root, "gate", self.cfg, label="waiter"):
                pass
        with mock.patch.object(slots.os, "replace", replace):
            with slots.acquire(self.root, "gate", self.cfg, label="someone else"):
                th = threading.Thread(target=wait)
                th.start()
                self.assertTrue(until(lambda: seen))
            th.join(60)
        self.assertEqual(seen[0], ["waiter"])

    def test_two_queued_tickets_land_in_one_gate_run_with_the_slot_holder(self):
        ws = [self.wt(t) for t in ("T-1", "T-2", "T-3")]
        out = self.queue_up(["T-1", "T-2", "T-3"], ws)
        for t in ("T-1", "T-2", "T-3"):
            self.assertEqual(out[t].code, merge.OK, f"{t}: {out[t].message}")
            self.assertTrue((self.root / f"{t}.txt").exists())
        self.assertEqual(self.runs(), 1)
        self.assertIn("landed in a batch with T-1", out["T-2"].message)
        self.assertIn("landed in a batch with T-1", out["T-3"].message)
        self.assertEqual(out["T-2"].gate_runs, 0)
        self.assertIn("merge_batch", self.kinds())

    def test_red_in_a_batch_bisects_to_the_bad_ticket(self):
        ws = [self.wt("T-1"), self.wt("T-2", "BROKEN")]
        out = self.queue_up(["T-1", "T-2"], ws)
        self.assertEqual(out["T-1"].code, merge.OK, out["T-1"].message)
        self.assertEqual(out["T-2"].code, merge.RED, out["T-2"].message)
        self.assertIn("batch with T-1", out["T-2"].message)
        self.assertIn("(3 gate run(s))", out["T-1"].message)    # no '(; 3 gate run(s))' without mates
        self.assertTrue((self.root / "T-1.txt").exists())
        self.assertFalse((self.root / "BROKEN").exists())
        self.assertEqual(self.runs(), 3)                         # both, then each half
        self.assertEqual(merge.red_gate_log(self.root, "T-2").exists(), True)

    def test_each_result_names_only_the_mates_that_landed_with_it(self):
        ws = [self.wt("T-1", "BROKEN"), self.wt("T-2"), self.wt("T-3")]
        out = self.queue_up(["T-1", "T-2", "T-3"], ws)
        self.assertEqual(out["T-1"].code, merge.RED, out["T-1"].message)
        self.assertIn("gate failed in a batch with T-2, T-3 (", out["T-1"].message)
        for t, mate in (("T-2", "T-3"), ("T-3", "T-2")):
            self.assertEqual(out[t].code, merge.OK, out[t].message)
            self.assertIn(f"landed in a batch with {mate};", out[t].message)
            self.assertNotIn("T-1", out[t].message)

    def test_batch_off_or_max_one_means_one_gate_each(self):
        self.cfg.setdefault("merge", {})["batch"] = False
        ws = [self.wt(t) for t in ("T-1", "T-2")]
        out = self.queue_up(["T-1", "T-2"], ws)
        self.assertEqual([out[t].code for t in ("T-1", "T-2")], [merge.OK, merge.OK])
        self.assertEqual(self.runs(), 2)

    def test_default_batch_takes_every_queued_waiter(self):
        self.assertEqual(config.SCHEMA["merge.batch_max"].default, 0)        # 0 = no cap
        self.cfg.setdefault("merge", {}).pop("batch_max", None)
        ts = [f"T-{i}" for i in range(1, 6)]           # more than the old cap of 4
        out = self.queue_up(ts, [self.wt(t) for t in ts])
        self.assertTrue(all(out[t].code == merge.OK for t in ts), {t: r.message for t, r in out.items()})
        self.assertEqual(self.runs(), 1)                         # all five in one gate run
        for t in ts[1:]:
            self.assertIn("landed in a batch with T-1", out[t].message)

    def test_batch_max_zero_batches_and_one_does_not(self):
        m = self.cfg.setdefault("merge", {})
        m["batch_max"] = 0
        self.assertTrue(merge.batching(self.cfg))
        m["batch_max"] = 1
        self.assertFalse(merge.batching(self.cfg))

    def test_batch_max_caps_the_batch(self):
        self.cfg.setdefault("merge", {})["batch_max"] = 2
        ws = [self.wt(t) for t in ("T-1", "T-2", "T-3")]
        out = self.queue_up(["T-1", "T-2", "T-3"], ws)
        self.assertTrue(all(out[t].code == merge.OK for t in out), {t: r.message for t, r in out.items()})
        self.assertEqual(self.runs(), 2)                         # T-1 + T-2 together, then T-3 alone
        self.assertIn("batch with T-1", out["T-2"].message)
        self.assertNotIn("batch", out["T-3"].message)


# ---------------------------------------------------------------- 4. a machine-wide gate cap

class MachineGateCap(unittest.TestCase):
    def test_default_is_two_and_a_third_gate_waits(self):
        self.assertEqual(registry.HOME_FIELDS["max_gates"][1], 2)
        self.assertEqual(slots.machine_gate_max(), 2)
        got = []
        with slots.machine_gate("p1 gate"), slots.machine_gate("p2 gate"):
            def third():
                with slots.machine_gate("p3 gate"):
                    got.append(time.monotonic())
            t = threading.Thread(target=third)
            t.start()
            self.assertTrue(until(lambda: len(slots.machine_status()["waiting"]) == 1))
            st = slots.machine_status()
            self.assertEqual((st["slots"], len(st["holders"])), (2, 2))
            self.assertEqual(got, [])
            text = "\n".join(slots.machine_lines(st))
            self.assertIn("all projects", text)
            self.assertIn("p1 gate", text)
            self.assertIn("p3 gate", text)
            released = time.monotonic()
        t.join(10)
        self.assertEqual(len(got), 1)
        self.assertGreaterEqual(got[0], released)

    def test_a_gate_that_frees_its_slot_and_queues_again_goes_behind_an_earlier_waiter(self):
        # a bisecting gate (one project) ends a half and queues the next at once, while another project's gate
        # has queued since before; with one slot free only the head of the queue may take it, not the first two.
        order = []
        with slots.machine_gate("other: long gate"):
            ctx = slots.machine_gate("webshop: bisect half 1")
            ctx.__enter__()

            def waiter():
                with slots.machine_gate("agentrykit: gate-T-56"):
                    order.append("T-56")
                    time.sleep(0.5)
            t = threading.Thread(target=waiter)
            t.start()
            self.assertTrue(until(lambda: len(slots.machine_status()["waiting"]) == 1))
            ctx.__exit__(None, None, None)
            with slots.machine_gate("webshop: bisect half 2"):
                order.append("half 2")
            t.join(10)
        self.assertEqual(order, ["T-56", "half 2"])

    def test_a_waiter_uses_a_slot_added_while_it_waits(self):
        """Raising [home] max_gates frees a slot for merges already waiting, without a restart."""
        got = threading.Event()
        cap = [2]
        with mock.patch.object(slots, "machine_gate_max", lambda: cap[0]), \
                slots.machine_gate("p1 gate"), slots.machine_gate("p2 gate"):
            def third():
                with slots.machine_gate("p3 gate"):
                    got.set()
            t = threading.Thread(target=third)
            t.start()
            self.assertTrue(until(lambda: len(slots.machine_status()["waiting"]) == 1))
            self.assertFalse(got.is_set())
            cap[0] = 3                                           # the owner raises max_gates 2 -> 3
            self.assertTrue(got.wait(10))                        # both others still hold theirs
        t.join(10)

    def test_slot_status_shows_the_machine_gates(self):
        r = TempRepo("")
        self.addCleanup(r.cleanup)
        import contextlib
        import io
        from agentrykit.cli import main
        cwd = os.getcwd()
        buf = io.StringIO()
        try:
            os.chdir(r.root)
            with slots.machine_gate("atlas: gate-T-9"), contextlib.redirect_stdout(buf):
                self.assertEqual(main(["slot", "status"]), 0)
        finally:
            os.chdir(cwd)
        self.assertIn("all projects", buf.getvalue())
        self.assertIn("atlas: gate-T-9", buf.getvalue())


# ---------------------------------------------------------------- 5. fairer CPU

class Nice(Base):
    def test_defaults(self):
        self.assertEqual(self.cfg["limits"]["gate_nice"], 10)
        self.assertEqual(self.cfg["limits"]["test_nice"], 15)

    def test_the_pre_gate_runs_at_test_nice(self):
        out = self.r.base / "nice.txt"
        self.cfg["commands"]["pre_gate"] = f"python3 -c 'import os; print(os.nice(0))' > {out}"
        w = self.wt("T-7")
        self.assertEqual(merge.merge_one(self.root, w, cfg=self.cfg).code, merge.OK)
        self.assertEqual(int(out.read_text()), min(19, os.nice(0) + 15))

    def test_the_targeted_test_shown_to_workers_runs_at_test_nice(self):
        cfg = {"commands": {"targeted_test": "pytest -q {files}"}, "limits": {"test_nice": 15}}
        self.assertEqual(roles.context(cfg, "developer")["targeted_test"], "nice -n 15 pytest -q {files}")
        cfg["commands"]["targeted_test"] = "nice python -m pytest {files}"     # already niced: left as it is
        self.assertEqual(roles.context(cfg, "developer")["targeted_test"], "nice python -m pytest {files}")
        cfg["limits"]["test_nice"] = 0
        cfg["commands"]["targeted_test"] = "pytest -q {files}"
        self.assertEqual(roles.context(cfg, "developer")["targeted_test"], "pytest -q {files}")


# ---------------------------------------------------------------- 6. the cockpit tick and the Status tab

class CockpitTickAndStatusTab(unittest.TestCase):
    def test_the_bar_refreshes_every_15_s(self):
        opts = dict(CB.session_options("acme"))
        self.assertEqual(opts["status-interval"], "15")

    def test_the_tick_runs_at_most_once_per_5_s(self):
        t0 = 1_000_000.0
        self.assertTrue(CB.tick_due("agentrykit-x", now=t0))
        self.assertFalse(CB.tick_due("agentrykit-x", now=t0 + 1))
        self.assertFalse(CB.tick_due("agentrykit-x", now=t0 + 4.9))
        self.assertTrue(CB.tick_due("agentrykit-y", now=t0 + 1))     # each session on its own
        self.assertTrue(CB.tick_due("agentrykit-x", now=t0 + 5.1))

    def test_the_tick_entry_point_lowers_itself_to_nice_10_and_skips_when_not_due(self):
        import runpy
        calls = []
        with mock.patch.object(CB, "tick_due", return_value=False), \
                mock.patch("os.nice", side_effect=lambda n: calls.append(n) or 0), \
                mock.patch("sys.argv", ["ak", "cockpit", "tick", "agentrykit-x"]), \
                self.assertRaises(SystemExit) as e:
            runpy.run_module("agentrykit.__main__", run_name="__main__")
        self.assertEqual(e.exception.code, 0)
        self.assertIn(10, calls)

    def test_the_status_tab_redraws_every_15_s_at_nice_10(self):
        self.assertEqual(statustab.REDRAW_SEC, 15)
        calls = []
        with mock.patch("os.nice", side_effect=lambda n: calls.append(n) or 0), \
                mock.patch.object(statustab, "projects", return_value=[]), \
                mock.patch.object(statustab, "page", return_value=([], [])):
            import io
            statustab.run(True, None, out=io.StringIO(), once=True)
        self.assertIn(10, calls)


if __name__ == "__main__":
    unittest.main()
