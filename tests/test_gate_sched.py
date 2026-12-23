"""Gates under load.
(1) Main moved mid-gate by commits touching the gated files: only the tests of what landed run again on the
    merged tree, not the whole gate (single ticket and train). A risky landing, or nothing to narrow to, still
    gates in full (single) / is refused (train), as before.
(2) The machine gate slots: when the load is over the core count, 1 gate at a time, waiters by ticket priority
    (P0 first), then arrival.
(3) The machine gate queue (every project's) for _home/overview.json; two projects gating at once."""
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import merge, ownerstate, slots, worktree
from agentrykit._ccommon import load_config, read_events
from agentrykit.board import board_for
from c_helpers import TempRepo, sh

# the machine gate scheduler sees no load (slots.machine_load): a busy box's loadavg would cap two gates to 1
os.environ.setdefault("AGENTRYKIT_GATE_LOAD", "0")

LOADED = {"AGENTRYKIT_GATE_LOAD": "999"}
TEN = "".join(f"{i}\n" for i in range(10))


def wait_for(cond, timeout: float = 20) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return
        time.sleep(0.02)
    raise AssertionError("condition never held")


class DeltaBase(unittest.TestCase):
    gate = 'gate = "echo full >> RAN"'
    slim = 'gate_slim = "echo slim {files} >> RAN; test ! -f bad.flag"'

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ran = Path(self.tmp.name) / "ran.log"
        cfg = (f'[commands]\n{self.gate}\n{self.slim}\n[worktree]\ndir = "../wt"\n').replace("RAN", str(self.ran))
        self.r = TempRepo(cfg)
        self.root = self.r.root
        self.cfg = load_config(self.root)
        self.commit(self.root, {"a.py": TEN})

    def tearDown(self):
        self.r.cleanup()
        self.tmp.cleanup()

    @staticmethod
    def commit(wt: Path, files: dict) -> None:
        for name, text in files.items():
            (wt / name).parent.mkdir(parents=True, exist_ok=True)
            (wt / name).write_text(text)
        sh("git add -A && git commit -qm work", wt)

    def wt(self, t, files):
        w = worktree.new(self.root, t, cfg=self.cfg)
        self.commit(w, files)
        return w

    def runs(self):
        return self.ran.read_text().splitlines() if self.ran.exists() else []

    def land_during_gate(self, files):
        """gate_run that lands `files` on main (as another merge would) during the first gate run."""
        real, side = merge.gate_run, []

        def gate_run(*a, **kw):
            if not side:
                self.commit(self.root, files)
                ownerstate.record_main(self.root, sh("git rev-parse main", self.root))
                side.append(1)
            return real(*a, **kw)
        return mock.patch.object(merge, "gate_run", gate_run)

    def deltas(self):
        return [e for e in read_events(self.root) if e.get("kind") == "delta_gate"]


class SingleTicketDelta(DeltaBase):
    def test_main_moved_on_the_tickets_file_reruns_only_what_landed(self):
        # a risky path makes the ticket's own gate the full one; the landing on a.py re-runs only a.py's tests
        w = self.wt("T-1", {"a.py": "top\n" + TEN[2:], "infra/main.tf": "x\n"})
        with self.land_during_gate({"a.py": TEN[:-2] + "end\n"}):
            res = merge.merge_one(self.root, w, cfg=self.cfg)
        self.assertEqual(res.code, merge.OK, res.message)
        self.assertEqual(self.runs(), ["full", "slim a.py"])
        self.assertEqual(res.gate_runs, 2)
        self.assertEqual([d["tickets"] for d in self.deltas()], [["T-1"]])
        self.assertEqual((self.root / "a.py").read_text().splitlines()[::9], ["top", "end"])

    def test_a_risky_landing_still_gates_in_full(self):
        w = self.wt("T-1", {"a.py": "top\n" + TEN[2:], "infra/main.tf": "x\n"})
        with self.land_during_gate({"a.py": TEN[:-2] + "end\n", "db/migrations/0001.sql": "x\n"}):
            res = merge.merge_one(self.root, w, cfg=self.cfg)
        self.assertEqual(res.code, merge.OK, res.message)
        self.assertEqual(self.runs(), ["full", "full"])
        self.assertEqual(self.deltas(), [])

    def test_the_delta_red_is_red(self):
        w = self.wt("T-1", {"a.py": "top\n" + TEN[2:], "infra/main.tf": "x\n"})
        with self.land_during_gate({"a.py": TEN[:-2] + "end\n", "bad.flag": "x\n"}):
            res = merge.merge_one(self.root, w, cfg=self.cfg)
        self.assertNotEqual(res.code, merge.OK, res.message)
        self.assertEqual(self.runs(), ["full", "slim a.py bad.flag"])
        self.assertEqual(sh("git show main:a.py", self.root).splitlines()[0], "0")


class TrainDelta(DeltaBase):
    def test_a_train_lands_after_rerunning_only_what_landed(self):
        self.wt("T-1", {"a.py": "top\n" + TEN[2:]})
        self.wt("T-2", {"b.py": "b\n"})
        with self.land_during_gate({"a.py": TEN[:-2] + "end\n"}):
            res = merge.merge_train(self.root, ["T-1", "T-2"], cfg=self.cfg)
        self.assertEqual(res.code, merge.OK, res.message)
        self.assertEqual(sorted(res.merged), ["T-1", "T-2"])
        self.assertEqual(self.runs(), ["slim a.py b.py", "slim a.py"])
        self.assertEqual([d["tickets"] for d in self.deltas()], [["T-1", "T-2"]])
        self.assertEqual((self.root / "a.py").read_text().splitlines()[::9], ["top", "end"])
        self.assertTrue((self.root / "b.py").exists())

    def test_a_red_delta_lands_nothing(self):
        self.wt("T-1", {"a.py": "top\n" + TEN[2:]})
        self.wt("T-2", {"b.py": "b\n"})
        with self.land_during_gate({"a.py": TEN[:-2] + "end\n", "bad.flag": "x\n"}):
            res = merge.merge_train(self.root, ["T-1", "T-2"], cfg=self.cfg)
        self.assertNotEqual(res.code, merge.OK, res.message)
        self.assertIn("tests of what landed fail", res.message)
        self.assertFalse((self.root / "b.py").exists())


class SchedulerBase(unittest.TestCase):
    def setUp(self):
        for p in (mock.patch.object(slots, "POLL", 0.02), mock.patch.dict(os.environ, LOADED)):
            p.start()
            self.addCleanup(p.stop)
        self.release = {}
        self.order = []

    def gate(self, name, priority=1, project="", tickets=()):
        """A thread that holds a machine gate slot until self.release[name] is set."""
        ev = self.release[name] = threading.Event()

        def run():
            with slots.machine_gate(name, priority=priority, project=project, tickets=tickets):
                self.order.append(name)
                ev.wait(20)
        t = threading.Thread(target=run, daemon=True)
        t.start()
        self.addCleanup(lambda: (ev.set(), t.join(5)))
        return t

    def waiting(self):
        return [w["label"] for w in slots.machine_status()["waiting"]]


class LoadCap(SchedulerBase):
    def test_limit_follows_the_load(self):
        with mock.patch.object(os, "cpu_count", return_value=8):
            with mock.patch.dict(os.environ, {"AGENTRYKIT_GATE_LOAD": "9"}):
                self.assertEqual(slots.machine_gate_limit(), (1, "load 9.0 > 8 cores: 1 gate at a time"))
            with mock.patch.dict(os.environ, {"AGENTRYKIT_GATE_LOAD": "7.5"}):
                self.assertEqual(slots.machine_gate_limit(), (2, ""))

    def test_under_load_a_second_gate_waits_then_p0_goes_before_an_earlier_p2(self):
        self.gate("running")
        wait_for(lambda: self.order == ["running"])
        self.gate("p2", priority=slots.priority_rank("P2"))
        wait_for(lambda: self.waiting() == ["p2"])
        self.gate("p0", priority=slots.priority_rank("P0"))
        wait_for(lambda: self.waiting() == ["p0", "p2"])           # P0 first, though it came later
        self.assertIn("1 gate at a time", "\n".join(slots.machine_lines(slots.machine_status())))
        self.release["running"].set()
        wait_for(lambda: self.order == ["running", "p0"])
        self.assertEqual(self.waiting(), ["p2"])
        self.release["p0"].set()
        wait_for(lambda: self.order == ["running", "p0", "p2"])

    def test_without_load_two_gates_run(self):
        with mock.patch.dict(os.environ, {"AGENTRYKIT_GATE_LOAD": "0"}):
            self.gate("a")
            self.gate("b")
            wait_for(lambda: sorted(self.order) == ["a", "b"])

    def test_priority_rank(self):
        self.assertEqual([slots.priority_rank(p) for p in ("P0", "P1", "P2", None, "x")], [2, 1, 0, 1, 1])


class TwoProjects(SchedulerBase):
    def test_the_queue_shows_both_projects(self):
        self.gate("beta: gate-T-7", project="beta", tickets=["T-7"], priority=0)
        wait_for(lambda: len(self.order) == 1)
        self.gate("alpha: gate-T-1", project="alpha", tickets=["T-1"], priority=2)
        wait_for(lambda: self.waiting() == ["alpha: gate-T-1"])
        q = slots.machine_queue()
        self.assertEqual((q["max"], q["limit"]), (2, 1))
        self.assertIn("cores", q["why"])
        self.assertEqual([(g["project"], g["tickets"], g["priority"]) for g in q["running"]], [("beta", ["T-7"], "P2")])
        self.assertEqual([(g["project"], g["tickets"], g["priority"]) for g in q["waiting"]],
                         [("alpha", ["T-1"], "P0")])

    def test_a_real_merge_queues_behind_another_projects_gate_with_its_tickets_priority(self):
        r = TempRepo('[commands]\ngate = "true"\n[worktree]\ndir = "../wt"\n[project]\nname = "alpha"\n')
        self.addCleanup(r.cleanup)
        cfg = load_config(r.root)
        tid = board_for(r.root).add("developer", "urgent", priority="P0")["id"]
        w = worktree.new(r.root, tid, cfg=cfg)
        (w / "x.py").write_text("x\n")
        sh("git add -A && git commit -qm work", w)
        self.gate("beta: gate-T-9", project="beta", tickets=["T-9"])
        wait_for(lambda: len(self.order) == 1)
        out = []
        t = threading.Thread(target=lambda: out.append(merge.merge_one(r.root, w, cfg=cfg)), daemon=True)
        t.start()
        wait_for(lambda: slots.machine_queue()["waiting"])
        g = slots.machine_queue()["waiting"][0]
        self.assertEqual((g["project"], g["tickets"], g["priority"]), ("alpha", [tid], "P0"))
        self.release["beta: gate-T-9"].set()
        t.join(30)
        self.assertEqual(out[0].code, merge.OK, out[0].message)
        self.assertEqual(slots.machine_queue()["waiting"], [])


if __name__ == "__main__":
    unittest.main()
