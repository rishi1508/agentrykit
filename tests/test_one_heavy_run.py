"""`[home] one_heavy_run`: one heavy test run at a time on the machine, whatever the project; P0 first, then
the nearest deadline, then priority, then arrival; no deadlock with a gate's own heavy job."""
from __future__ import annotations

import contextlib
import io
import json
import os
import signal
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import maincheck, merge, registry, slots
from agentrykit._ccommon import load_config
from c_helpers import TempRepo


KIT = str(Path(__file__).resolve().parent.parent)


def until(f, secs=20.0):
    end = time.monotonic() + secs
    while time.monotonic() < end:
        if f():
            return True
        time.sleep(0.05)
    return False


class Base(unittest.TestCase):
    on = 1

    def setUp(self):
        self.a, self.b = TempRepo('[project]\nname = "a"\n'), TempRepo('[project]\nname = "b"\n')
        self.addCleanup(self.a.cleanup)
        self.addCleanup(self.b.cleanup)
        self.dir = self.a.base / "machine"
        (self.dir / "queue").mkdir(parents=True)
        real = registry.home_value
        env = {k: v for k, v in os.environ.items() if k not in ("AK_GATE", "AK_MACHINE_GATE", "AGENTRYKIT_TICKET")}
        for p in (mock.patch.object(slots, "machine_dir", lambda: self.dir),
                  mock.patch.object(registry, "home_value",
                                    lambda k: self.on if k == "one_heavy_run" else 2 if k == "max_gates" else real(k)),
                  mock.patch.dict(os.environ, {**env, "AGENTRYKIT_GATE_LOAD": "0"}, clear=True)):
            p.start()
            self.addCleanup(p.stop)
        self.log = self.a.base / "order"
        self.errors = []

    def job(self, repo, name, secs=0.4, **kw):
        cmd = f"echo +{name} >> {self.log}; sleep {secs}; echo -{name} >> {self.log}"
        return slots.run_in_slot(repo.root, "heavy", cmd, cfg=load_config(repo.root), label=name, **kw)

    def spawn(self, f, *a, **kw):
        def go():
            try:
                f(*a, **kw)
            except BaseException as e:  # noqa: BLE001 - shown by the test
                self.errors.append(e)
        t = threading.Thread(target=go, daemon=True)
        t.start()
        self.addCleanup(t.join, 20)
        return t

    def lines(self):
        return self.log.read_text().split() if self.log.exists() else []

    def waiting(self, n):
        self.assertTrue(until(lambda: len(slots.machine_status()["waiting"]) == n), slots.machine_status())


class OneAtATime(Base):
    def test_heavy_jobs_of_two_projects_take_turns(self):
        ts = [self.spawn(self.job, r, n) for r, n in ((self.a, "x"), (self.b, "y"))]
        [t.join(20) for t in ts]
        x = self.lines()
        self.assertEqual((len(x), x[0][1:], x[2][1:]), (4, x[1][1:], x[3][1:]), x)

    def test_a_gate_and_another_projects_heavy_job_take_turns(self):
        with slots.machine_gate("a: gate", project="a"):
            t = self.spawn(self.job, self.b, "y")
            self.waiting(1)
            time.sleep(0.5)
            self.assertEqual(self.lines(), [])
        t.join(20)
        self.assertEqual(self.lines(), ["+y", "-y"])

    def test_a_gates_own_heavy_job_runs_inside_its_turn(self):
        with slots.machine_gate("a: gate", project="a"):
            # a worker of the same project that queued first holds nothing the gate's job needs
            t = self.spawn(self.job, self.a, "worker", 0)
            self.waiting(1)
            with mock.patch.dict(os.environ, slots.turn_env()):
                self.assertTrue(slots.in_turn())
                self.assertEqual(self.job(self.a, "inner", 0, wait_max=2), 0)
        t.join(20)
        self.assertEqual(self.lines(), ["+inner", "-inner", "+worker", "-worker"])

    def test_the_mark_of_a_holder_that_is_gone_counts_for_nothing(self):
        with slots.machine_gate("a: gate"):
            env = slots.turn_env()
        with mock.patch.dict(os.environ, env):
            self.assertFalse(slots.in_turn())

    def test_the_command_is_told_it_is_in_the_turn(self):
        out = self.a.base / "env"
        slots.run_in_slot(self.a.root, "heavy", f'echo "$AK_MACHINE_GATE" > {out}', cfg=load_config(self.a.root))
        self.assertEqual(out.read_text().strip(), str(os.getpid()))
        log = self.a.base / "g.log"
        merge.gate_run(load_config(self.a.root), self.a.root, f'echo "$AK_MACHINE_GATE" > {out}2', self.a.root, 1, log)
        self.assertEqual(Path(f"{out}2").read_text().strip(), str(os.getpid()))

    def test_a_label_that_starts_with_a_ticket_names_it(self):
        import contextlib
        seen = []
        with mock.patch.dict(os.environ), mock.patch.object(
                slots, "heavy_turn", lambda *a, tickets=(), **k: seen.append(list(tickets)) or contextlib.nullcontext()):
            os.environ.pop("AGENTRYKIT_TICKET", None)
            for label in ("T-12 figures", "T-13-figures", "utf-8 check", "the tests of T-9"):
                slots.run_in_slot(self.a.root, "heavy", ["true"], cfg=load_config(self.a.root), label=label)
        self.assertEqual(seen, [["T-12"], ["T-13"], [], []])

    def test_wait_max_gives_up_with_125(self):
        with slots.machine_gate("a: gate"):
            self.assertEqual(self.job(self.b, "y", wait_max=0.3), 125)
        self.assertEqual((self.lines(), slots.machine_status()["waiting"]), ([], []))

    def browser(self, repo, cmd="true", **kw):
        return slots.run_in_slot(repo.root, "browser", cmd, cfg=load_config(repo.root), **kw)

    def test_browser_jobs_take_a_place_in_the_line(self):
        with slots.machine_gate("a: gate"):
            self.assertEqual(self.browser(self.b, wait_max=0.3), 125)
        self.spawn(self.browser, self.b, "sleep 2", label="T-5 walk", max_hold=3600)
        self.assertTrue(until(lambda: [h["label"] for h in slots.machine_status()["holders"]] == ["b: T-5 walk"]))
        self.assertEqual(self.job(self.a, "x", wait_max=0.3), 125)

    def test_a_browser_job_inside_a_holders_command_does_not_wait_for_it(self):
        with slots.machine_gate("b: gate"), mock.patch.dict(os.environ, slots.turn_env()):
            self.assertEqual(self.browser(self.b, wait_max=2), 0)

    def test_emulator_jobs_do_not_wait(self):
        with slots.machine_gate("a: gate"):
            self.assertEqual(slots.run_in_slot(self.b.root, "emulator", "true", cfg=load_config(self.b.root),
                                               wait_max=2), 0)

    def test_over_goes_by_the_time_the_job_asked_for(self):
        cfg = load_config(self.b.root)
        st = lambda asked: "\n".join(slots.status_lines({"browser": {  # noqa: E731
            "slots": 1, "waiting": [], "max_hold_min": 30, "holders": [{"slot": 0, "pid": 1, "held_sec": 4860, **asked}]}}))
        self.assertIn("81m OVER", st({}))
        self.assertNotIn("OVER", st({"max_hold": 480 * 60}))
        self.spawn(slots.run_in_slot, self.b.root, "browser", "sleep 1", cfg=cfg, max_hold=480 * 60)
        self.assertTrue(until(lambda: [h.get("max_hold") for h in slots.holders(self.b.root, "browser")] == [480 * 60]))

    def test_a_job_that_could_not_start_is_passed_over(self):
        real = slots._cannot_start
        with mock.patch.object(slots, "_cannot_start",
                               lambda root, cfg, k: "needs 10 GB free" if root == self.b.root else real(root, cfg, k)):
            self.spawn(self.job, self.b, "y", 0, wait_max=5)
            self.waiting(1)
            self.assertTrue(until(lambda: slots.machine_status()["waiting"][0]["hold"]))
            self.assertIn("[needs 10 GB free]", "\n".join(slots.machine_lines(slots.machine_status())))
            self.assertEqual(self.job(self.a, "x", 0, wait_max=3), 0)
            self.assertEqual(self.lines(), ["+x", "-x"])

    def test_a_job_behind_its_own_projects_job_keeps_its_place(self):
        slots.set_deadline("a", time.time() + 3600)
        self.spawn(self.job, self.a, "a1", 1.5)
        self.assertTrue(until(lambda: self.lines() == ["+a1"]))
        self.spawn(self.job, self.b, "b1", 0)
        self.waiting(1)
        self.spawn(self.job, self.a, "a2", 0)
        self.waiting(2)
        time.sleep(0.6)
        self.assertEqual([(w["label"], w["hold"]) for w in slots.machine_status()["waiting"]],
                         [("a: a2", False), ("b: b1", False)])
        self.assertTrue(until(lambda: len(self.lines()) == 6))
        self.assertEqual(self.lines(), ["+a1", "-a1", "+a2", "-a2", "+b1", "-b1"])


class OwnShare(unittest.TestCase):
    """A heavy run gets a cgroup of its own with a small share, where the machine has them."""

    def test_the_command_runs_as_itself(self):
        argv = slots.own_share('echo "$0 $$"; exit 7')
        if not argv:
            self.skipTest("no systemd user session here")
        p = subprocess.Popen(argv, stdout=subprocess.PIPE, text=True)
        out = p.communicate(timeout=20)[0]
        self.assertEqual((out.split(), p.returncode), (["/bin/sh", str(p.pid)], 7))
        self.assertIn(slots.TESTS_SCOPE, " ".join(argv))

    def test_without_systemd_the_command_runs_as_before(self):
        with mock.patch.object(slots.shutil, "which", lambda _n: None):
            self.assertIsNone(slots.own_share("true"))
        with mock.patch.object(slots.shutil, "which", lambda _n: "/bin/false"):
            self.assertIsNone(slots.own_share(["true"]))


class Order(Base):
    def order(self, *waiters):
        """The order in which `waiters` (name, kwargs) get the slot after queueing in the order given."""
        got = []

        def go(name, kw):
            with slots.machine_gate(name, **kw):
                got.append(name)
        with slots.machine_gate("first"):
            for i, (name, kw) in enumerate(waiters):
                self.spawn(go, name, kw)
                self.waiting(i + 1)
        self.assertTrue(until(lambda: len(got) == len(waiters)))
        return got

    def test_p0_then_nearest_deadline_then_priority_then_arrival(self):
        now = time.time()
        slots.set_deadline("a:T-1", now + 7200)
        slots.set_deadline("b", now + 3600)
        self.assertEqual(self.order(("late", {"priority": 0}), ("p1", {"priority": 1}), ("p1b", {"priority": 1}),
                                    ("in2h", {"priority": 0, "project": "a", "tickets": ["T-1"]}),
                                    ("in1h", {"priority": 0, "project": "b", "tickets": ["T-1"]}),
                                    ("p0", {"priority": 2})),
                         ["p0", "in1h", "in2h", "p1", "p1b", "late"])

    def test_a_deadline_long_past_no_longer_counts(self):
        slots.set_deadline("a", time.time() - slots.DEADLINE_KEEP_SEC - 60)
        slots.set_deadline("b", time.time() - 60)
        self.assertEqual(list(slots.deadlines()), ["b"])
        slots.set_deadline("b", None)
        self.assertEqual(slots.deadlines(), {})


    def test_a_main_check_that_waited_two_hours_goes_before_all_but_p0(self):
        slots.set_deadline("b", time.time() + 3600)
        w = [("p1", {"priority": 1}), ("due", {"project": "b"}), ("p0", {"priority": 2}),
             ("check", {"priority": 0, "ages": True})]
        self.assertEqual(self.order(*w), ["p0", "due", "p1", "check"])
        with mock.patch.object(slots, "AGED_SEC", 0):
            self.assertEqual(self.order(*w), ["p0", "check", "due", "p1"])


class FairTurns(Base):
    """P0 runs and a deadline of one project kept every other project out for an hour."""
    old = ()        # waiters that were started with older code

    def test_one_started_with_older_code_is_never_put_first(self):
        self.turns(a=60, b=3600)
        self.old = ("b1", "b2")
        self.assertEqual(self.names(*self.W)[0], "a1")
        self.old = ("b1",)
        self.assertEqual(self.names(*self.W)[0], "b2")

    def turns(self, **ago):
        (self.dir / "turns.json").write_text(json.dumps({k: time.time() - v for k, v in ago.items()}))

    def names(self, *waiters, holder="a"):
        """The order of waiters (name, project, priority, minutes waited), while `holder` has the slot."""
        for i, (name, project, prio, mins) in enumerate(waiters):
            at = time.time() - mins * 60
            (self.dir / "queue" / f"{i:03d}-{os.getpid()}.q").write_text(json.dumps(
                {"pid": os.getpid(), "label": name, "project": project, "priority": prio, "ts": at,
                 "fair": name not in self.old}))
        with mock.patch.object(slots, "_holders", lambda d: [{"project": holder, "slot": 0}] if holder else []):
            return [w["label"] for w in slots._machine_waiters(self.dir)]

    W = (("a1", "a", 2, 40), ("a2", "a", 2, 5), ("b1", "b", 1, 31), ("b2", "b", 0, 45), ("c1", "c", 0, 10))

    def test_a_project_without_a_turn_for_30_minutes_goes_next(self):
        self.turns(a=60, b=3600)
        self.assertEqual(self.names(*self.W), ["b1", "a1", "a2", "b2", "c1"])

    def test_after_its_one_run_the_usual_order_holds_again(self):
        self.turns(a=600, b=60)
        self.assertEqual(self.names(*self.W), ["a1", "a2", "b1", "b2", "c1"])

    def test_not_while_a_run_of_it_is_going(self):
        self.turns(a=60, b=3600)
        self.assertEqual(self.names(*self.W, holder="b")[0], "a1")

    def test_of_two_the_one_whose_turn_is_longest_ago(self):
        self.turns(a=60, b=3600, c=7200)
        self.assertEqual(self.names(*self.W[:4], ("c1", "c", 0, 33))[0], "c1")

    def test_not_while_two_may_run(self):
        self.turns(a=60, b=3600)
        with mock.patch.object(slots, "machine_gate_limit", lambda: (2, "")):
            self.assertEqual(self.names(*self.W)[0], "a1")

    def test_a_turn_is_written_down_and_the_queue_goes_by_it(self):
        with mock.patch.object(slots, "TURN_SEC", 0.5):
            got = []

            def go(name, **kw):
                with slots.machine_gate(name, **kw):
                    got.append(name)
                    time.sleep(0.1)
            with slots.machine_gate("first", project="a"):
                for i, (n, pr) in enumerate((("a1", 2), ("a2", 2), ("b1", 1), ("b2", 1))):
                    self.spawn(go, n, project=n[0], priority=pr)
                    self.waiting(i + 1)
                time.sleep(0.6)
            self.assertTrue(until(lambda: len(got) == 4))
        self.assertEqual(got[0], "b1")
        self.assertLess(got.index("a1"), got.index("b2"))
        self.assertEqual(set(slots._turns(self.dir, "turns.json")), {"a", "b"})


class Died(Base):
    """A holder or waiter that is gone (its process killed, its chat closed) stops nobody."""
    CODE = """if 1:
        import sys, time
        from pathlib import Path
        from agentrykit import registry, slots
        slots.machine_dir = lambda: Path(sys.argv[1])
        registry.home_value = lambda k: 1
        with slots.machine_gate(sys.argv[2], priority=2):
            time.sleep(600)
        """

    def other(self, name):
        p = subprocess.Popen([sys.executable, "-c", self.CODE, str(self.dir), name],
                             env={**os.environ, "PYTHONPATH": KIT})
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        return p

    def test_a_killed_holder_and_a_killed_waiter_give_their_turn_back(self):
        h = self.other("holder")
        self.assertTrue(until(lambda: slots.machine_status()["holders"]))
        w = self.other("waiter")
        self.waiting(1)
        t = self.spawn(self.job, self.b, "next", 0)
        self.waiting(2)
        w.kill()
        w.wait()
        h.kill()
        h.wait()
        t.join(10)
        self.assertEqual(self.lines(), ["+next", "-next"])

    def test_a_closed_chat_stops_its_job_and_frees_the_slot(self):
        code = ("import sys; from pathlib import Path; from agentrykit import registry, slots; "
                "slots.machine_dir = lambda: Path(sys.argv[1]); registry.home_value = lambda k: 1; "
                "slots.run_in_slot(Path(sys.argv[2]), 'heavy', 'echo $$ > ' + sys.argv[3] + '; exec sleep 600')")
        pidf = self.a.base / "pid"
        p = subprocess.Popen([sys.executable, "-c", code, str(self.dir), str(self.a.root), str(pidf)],
                             env={**os.environ, "PYTHONPATH": KIT})
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        self.assertTrue(until(lambda: pidf.exists() and pidf.read_text().strip()))
        p.send_signal(signal.SIGHUP)     # what a closed terminal sends
        p.wait(20)
        self.assertFalse(slots._pid_alive(int(pidf.read_text())))
        self.assertEqual(self.job(self.b, "next", 0, wait_max=3), 0)


class EndedWhileWaiting(unittest.TestCase):
    """A job ended in the queue leaves a line, not an empty log that looks like a pass."""

    def test_it_says_that_the_command_never_started(self):
        repo = TempRepo('[project]\nname = "a"\n[limits]\nheavy_slots = 1\n')
        self.addCleanup(repo.cleanup)
        ran = repo.base / "ran"
        code = ("import signal, sys; from pathlib import Path; from agentrykit import slots; "
                "signal.signal(signal.SIGINT, signal.default_int_handler); "      # ignored under a gate started with `&`
                "sys.exit(slots.run_in_slot(Path(sys.argv[1]), 'browser', 'touch ' + sys.argv[2], label='my tests'))")
        with slots.acquire(repo.root, "browser", load_config(repo.root), label="other"):
            queue = slots._kind_dir(repo.root, "browser") / "queue"
            for sig in (signal.SIGINT, signal.SIGTERM):
                p = subprocess.Popen([sys.executable, "-c", code, str(repo.root), str(ran)], stderr=subprocess.PIPE,
                                     text=True, cwd=Path(slots.__file__).parents[1])
                end = time.monotonic() + 20
                while not any(f.name.endswith(f"-{p.pid}.q") for f in queue.glob("*")) and time.monotonic() < end:
                    time.sleep(0.05)
                time.sleep(0.3)
                p.send_signal(sig)
                err = p.communicate(timeout=20)[1]
                self.assertEqual(p.returncode, 128 + sig, err)
                self.assertIn("ended while waiting in the queue, the command never started: my tests", err)
                self.assertNotIn("Traceback", err)
                self.assertFalse([f for f in queue.glob("*") if f"-{p.pid}." in f.name])
        self.assertFalse(ran.exists())


class MainCheck(Base):
    def test_a_local_main_check_waits_and_then_checks_the_newest_main(self):
        cfg = load_config(self.a.root)
        with mock.patch.object(maincheck, "command", lambda r, c: "true"), \
                mock.patch.object(maincheck, "poll_command", lambda r, c: ""):
            out = []
            with slots.machine_gate("b: gate"):
                t = self.spawn(lambda: out.append(maincheck.check_now(self.a.root, cfg)))
                self.waiting(1)
                self.a.commit_on(self.a.root, "new.txt", "x\n")
                head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.a.root, capture_output=True,
                                      text=True).stdout.strip()
            t.join(30)
        self.assertEqual((self.errors, out[0]["result"], out[0]["sha"]), ([], "green", head))

    def test_one_that_only_starts_a_run_elsewhere_does_not_wait(self):
        with mock.patch.object(maincheck, "command", lambda r, c: "echo 7"), \
                mock.patch.object(maincheck, "poll_command", lambda r, c: "true"), slots.machine_gate("b: gate"):
            self.assertEqual(maincheck.check_now(self.a.root, load_config(self.a.root))["result"], "pending")


class Off(Base):
    on = 0

    def test_off_changes_nothing(self):
        self.assertEqual(slots.machine_gate_limit()[0], 2)
        with slots.machine_gate("a: gate"), slots.machine_gate("b: gate"):
            self.assertEqual(self.job(self.a, "x", 0, wait_max=2), 0)

    def test_it_is_off_unless_set(self):
        self.assertEqual(registry.HOME_FIELDS["one_heavy_run"][1], 0)


class TwoAtATime(Base):
    on, free = 2, 20.0

    def setUp(self):
        super().setUp()
        for p in (mock.patch.object(slots, "mem_available_gb", lambda: self.free),
                  mock.patch.object(slots, "state_dir", lambda root: root / ".agentrykit" / "state")):   # each project its own
            p.start()
            self.addCleanup(p.stop)

    def overlap(self):
        return self.lines()[:2] in (["+x", "+y"], ["+y", "+x"])

    def both(self, a, b, secs=1.5):
        for r, n in ((a, "x"), (b, "y")):
            self.spawn(self.job, r, n, secs)
        self.assertTrue(until(lambda: len(self.lines()) == 4), (self.lines(), self.errors))

    def test_two_projects_run_side_by_side(self):
        self.both(self.a, self.b, 6)
        self.assertTrue(self.overlap(), self.lines())

    def test_one_project_never_takes_both_from_one_checkout_or_ticket(self):
        self.both(self.a, self.a)
        self.assertFalse(self.overlap(), self.lines())

    def tree(self, name):
        d = self.a.base / name
        (d / ".git").mkdir(parents=True)
        return str(d)

    def test_one_project_takes_both_while_no_other_waits(self):
        for n in "xy":                                   # its own limit is one heavy job: the second one does not wait for that
            self.spawn(self.job, self.a, n, 6, cwd=self.tree(n))
        self.assertTrue(until(lambda: len(self.lines()) == 4), (self.lines(), self.errors))
        self.assertTrue(self.overlap(), self.lines())

    def test_two_that_start_in_one_moment_do_not_wait_for_the_projects_slot(self):
        real, both = slots._picking, threading.Barrier(2)

        @contextlib.contextmanager
        def together(root):             # both looked, and saw the project's slot free
            with contextlib.suppress(threading.BrokenBarrierError):
                both.wait(3)
            with real(root):
                yield
        with mock.patch.object(slots, "_picking", together):
            for n in "xy":
                self.spawn(self.job, self.a, n, 8, cwd=self.tree(n))
            self.assertTrue(until(lambda: len(self.lines()) == 2), (self.lines(), self.errors))
        self.assertTrue(self.overlap(), self.lines())

    def test_the_next_free_place_is_the_other_projects(self):
        for n, secs in (("a1", 5), ("a2", 14)):
            self.spawn(self.job, self.a, n, secs, cwd=self.tree(n))
        self.assertTrue(until(lambda: len(self.lines()) == 2), self.lines())
        self.spawn(self.job, self.a, "a3", cwd=self.tree("a3"))
        self.waiting(1)
        self.job(self.b, "b1")
        self.assertEqual([x for x in self.lines() if x[1:] in ("b1", "a3")][:1], ["+b1"])

    def test_the_nearest_deadline_takes_both_places(self):
        slots.set_deadline("a", time.time() + 3600)
        for n, secs in (("a1", 5), ("a2", 14)):
            self.spawn(self.job, self.a, n, secs, cwd=self.tree(n))
        self.assertTrue(until(lambda: len(self.lines()) == 2), self.lines())
        self.spawn(self.job, self.b, "b1")
        self.waiting(1)
        self.job(self.a, "a3", cwd=self.tree("a3"))
        self.assertEqual([x for x in self.lines() if x[1:] in ("b1", "a3")][:1], ["+a3"])

    def second(self, *waiters, turn=60):
        """What keeps project a's second run out beside its first, with these others waiting: (priority, minutes waited)."""
        (self.dir / "turns.json").write_text(json.dumps({"b": time.time() - turn}))
        for i, (project, prio, mins) in enumerate((("a", 1, 1), *waiters)):
            (self.dir / "queue" / f"{i:03d}-{os.getpid()}.q").write_text(json.dumps(
                {"pid": os.getpid(), "label": project, "project": project, "priority": prio,
                 "ts": time.time() - mins * 60, "fair": True}))
        mine = {"project": "a", "tickets": [], "tree": "/a3"}
        with mock.patch.object(slots, "_holders", lambda d: [{"project": "a", "slot": 0, "tree": "/a1"}]):
            return slots._second(self.dir, slots._machine_waiters(self.dir),
                                 self.dir / "queue" / f"000-{os.getpid()}.q", mine, 2, "")

    def test_a_deadline_gives_way_to_p0_a_nearer_one_and_a_long_wait(self):
        held = "a heavy run of this project is going and another project waits"
        self.assertEqual(self.second(("b", 1, 5)), held, "no deadline")
        slots.set_deadline("a", time.time() + 3600)
        self.assertEqual(self.second(("b", 1, 5)), "")
        self.assertEqual(self.second(("b", 2, 5)), held, "P0")
        self.assertEqual(self.second(("b", 1, 31), turn=3600), held, "30 minutes without a turn")
        self.assertEqual(self.second(("b", 1, 31), turn=600), "")
        slots.set_deadline("b", time.time() + 1800)
        self.assertEqual(self.second(("b", 1, 5)), held, "a nearer deadline")

    def test_slot_first_lets_a_project_go_before_another(self):
        def first(until):
            (self.dir / "first.json").write_text(json.dumps({"project": "b", "before": ["a"], "until": until, "why": "w"}))
        first(time.time() + 3600)
        self.spawn(self.job, self.b, "b1", 3, cwd=self.tree("b1"))
        self.spawn(self.job, self.b, "b2", 14, cwd=self.tree("b2"))
        self.assertTrue(until(lambda: len(self.lines()) == 2), (self.lines(), self.errors))
        self.spawn(self.job, self.a, "a1")
        self.waiting(1)
        self.job(self.b, "b3", cwd=self.tree("b3"))
        self.assertTrue(until(lambda: "-a1" in self.lines()), self.lines())     # nobody of b waits: a's turn
        self.assertLess(self.lines().index("+b3"), self.lines().index("+a1"))

    def test_who_yields_to_slot_first(self):
        me, mine = Path("a"), {"project": "a"}
        b = {"project": "b", "file": Path("b")}

        def yields(w, mine=mine, until=3600):
            (self.dir / "first.json").write_text(json.dumps({"project": "b", "before": ["a"], "until": time.time() + until, "why": "w"}))
            return bool(slots._yields(self.dir, [w], me, mine))
        self.assertTrue(yields(b))
        self.assertTrue(yields({**b, "hold": True, "why": slots.BESIDE}))
        self.assertFalse(yields({**b, "hold": True, "why": "needs 9 GB free"}), "it could not start")
        self.assertFalse(yields({**b, "project": "c"}))
        self.assertFalse(yields(b, {"project": "a", "live": True}))
        self.assertFalse(yields(b, {"project": "c"}))
        slots.set_deadline("b", time.time() + 3600)
        for i, (p, live) in enumerate((("b", False), ("a", True))):
            (self.dir / "queue" / f"{i:03d}-{os.getpid()}.q").write_text(json.dumps(
                {"pid": os.getpid(), "project": p, "priority": 2, "ts": time.time(), "live": live}))
        self.assertEqual([w["project"] for w in slots._machine_waiters(self.dir)], ["a", "b"], "something live goes first")
        self.assertFalse(yields(b, until=-1))

    def test_no_second_one_in_the_first_place_when_memory_got_short(self):
        self.spawn(self.job, self.a, "a1", 3)
        self.assertTrue(until(lambda: "+a1" in self.lines()))
        self.spawn(self.job, self.b, "b1", 9)
        self.assertTrue(until(lambda: "+b1" in self.lines()))
        self.free = 5.0
        self.job(self.a, "a2")
        self.assertEqual(self.lines()[-3:], ["-b1", "+a2", "-a2"])

    def test_one_alone_while_memory_is_short(self):
        self.free = 5.0
        self.both(self.a, self.b)
        self.assertFalse(self.overlap(), self.lines())

    def test_the_other_projects_run_goes_past_a_second_one_of_the_first(self):
        self.spawn(self.job, self.a, "a1", 8)
        self.assertTrue(until(lambda: "+a1" in self.lines()))
        self.spawn(self.job, self.a, "a2")
        self.waiting(1)
        self.job(self.b, "b1")
        self.assertEqual(self.lines(), ["+a1", "+b1", "-b1"])


class GateReady(Base):
    """`commands.gate_ready` is asked before the gate takes the machine's turn, and a gate that finds it can't
    start after all gives the turn back (exit 75)."""

    def setUp(self):
        super().setUp()
        self.ok = self.a.base / "ok"
        for p in (mock.patch.dict(os.environ, {"AGENTRYKIT_TRUST": "all"}), mock.patch.object(merge, "READY_SEC", 0.1),
                  mock.patch.object(merge, "GAVE_BACK_SEC", 1.5)):
            p.start()
            self.addCleanup(p.stop)

    def gate(self, cmd, ready=None, out=None):
        cfg = load_config(self.a.root)
        cfg["commands"]["gate_ready"] = f"test -e {self.ok} || {{ echo a walk is running; exit 1; }}" if ready is None else ready
        rc = merge.gate_run(cfg, self.a.root, cmd, self.a.root, 1, self.a.base / "g.log")[0]
        if out is not None:
            out.append(rc)

    def test_others_go_past_a_gate_that_could_not_start(self):
        out = []
        t = self.spawn(self.gate, f"echo +gate >> {self.log}", None, out)
        self.assertTrue(until(lambda: any(w["why"] == "a walk is running" and w["hold"]
                                          for w in slots.machine_status()["waiting"])))
        self.assertEqual(self.job(self.b, "y", 0, wait_max=5), 0)
        self.assertEqual(self.lines(), ["+y", "-y"])
        self.ok.touch()
        t.join(20)
        self.assertEqual((self.lines(), out), (["+y", "-y", "+gate"], [0]))

    def test_the_short_lane_waits_for_it_too(self):
        with mock.patch.object(slots, "short_lane", lambda *a, **k: {"what": "w", "short": lambda: "", "done": {}}):
            t = self.spawn(self.gate, f"echo +gate >> {self.log}")
            self.waiting(1)
            time.sleep(0.5)
            self.assertEqual(self.lines(), [])
            self.ok.touch()
            t.join(20)
        self.assertEqual(self.lines(), ["+gate"])

    def test_a_gate_that_exits_75_gives_the_turn_back_and_keeps_its_place(self):
        self.ok.touch()
        out, again = [], self.a.base / "again"
        t = self.spawn(self.gate, f"echo +gate >> {self.log}; test -e {again} || {{ touch {again}; sleep 1; exit 75; }}", None, out)
        self.assertTrue(until(lambda: self.lines() == ["+gate"]))
        since = time.time()
        self.assertEqual(self.job(self.b, "y", 0, wait_max=10), 0)
        self.assertEqual(self.lines(), ["+gate", "+y", "-y"])
        w = slots.machine_status()["waiting"]
        self.assertEqual(len(w), 1)
        self.assertLess(w[0]["ts"], since)
        self.assertIn("gave its turn back", w[0]["why"])
        t.join(20)
        self.assertEqual((self.lines(), out), (["+gate", "+y", "-y", "+gate"], [0]))

    def test_without_the_setting_75_is_a_failed_gate(self):
        out = []
        self.gate("exit 75", "", out)
        self.assertEqual(out, [75])

    def test_a_command_nobody_approved_is_not_run(self):
        ran = self.a.base / "ran"
        out = []
        with mock.patch.object(merge.trust, "allowed", lambda root, cfg, key: key != "commands.gate_ready"), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.gate("true", f"touch {ran}; exit 1", out)
        self.assertEqual((out, ran.exists()), ([0], False))
        self.assertIn("commands.gate_ready", err.getvalue())

    def test_no_answer_in_time_is_a_no(self):
        with mock.patch.object(merge, "READY_TIMEOUT", 0.2):
            self.assertIn("no answer", merge._ready_answer(self.a.root, "sleep 5"))
        self.assertEqual(merge._ready_answer(self.a.root, "true"), "")
        self.assertIn("exit 3", merge._ready_answer(self.a.root, "exit 3"))


class OneWaitsPerTicket(Base):
    def test_a_second_waiting_run_is_refused_or_takes_the_place(self):
        self.spawn(self.job, self.a, "big", 6)
        self.assertTrue(until(lambda: "+big" in self.lines()))
        env = {**os.environ, "AGENTRYKIT_TICKET": "T-7"}
        entry = {"pid": os.getppid(), "priority": 0, "ts": 1000.0, "label": "a: T-7 old", "project": "a", "tickets": ["T-7"]}
        (self.dir / "queue" / "1.q").write_text(json.dumps(entry))
        err = io.StringIO()
        with mock.patch.dict(os.environ, env), contextlib.redirect_stderr(err):
            self.assertEqual(self.job(self.a, "second"), 3)
            self.assertIn("T-7 already waits for the slot", err.getvalue())
            self.assertIsNone(slots.waiting_for("b", "T-7"), "another project's ticket")
            with mock.patch.object(slots.os, "kill") as kill:
                self.assertEqual(self.job(self.a, "new", replace=True, wait_max=1), 125)
        self.assertIn(mock.call(os.getppid(), signal.SIGTERM), kill.mock_calls)

    def test_a_gate_of_the_ticket_does_not_count(self):
        entry = {"pid": os.getppid(), "priority": 0, "ts": 1.0, "label": "a: gate-T-7-2026", "project": "a", "tickets": ["T-7"]}
        (self.dir / "queue" / "1.q").write_text(json.dumps(entry))
        self.assertIsNone(slots.waiting_for("a", "T-7"))


if __name__ == "__main__":
    unittest.main()
