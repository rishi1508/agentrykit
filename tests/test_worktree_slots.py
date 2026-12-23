import os
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path

from agentrykit import slots, worktree
from agentrykit._ccommon import load_config
from c_helpers import TempRepo, sh


class WorktreeTest(unittest.TestCase):
    def setUp(self):
        self.r = TempRepo('[worktree]\ndir = "../wt"\n[commands]\nworktree_setup = "touch .setup-ran"\n')
        self.root = self.r.root
        self.cfg = load_config(self.root)

    def tearDown(self):
        self.r.cleanup()

    def test_new_is_idempotent_and_runs_setup(self):
        p = worktree.new(self.root, "T-1", cfg=self.cfg)
        self.assertEqual(p, self.r.base / "wt" / "T-1")
        self.assertTrue((p / ".setup-ran").exists())
        self.assertEqual(sh("git rev-parse --abbrev-ref HEAD", p), "agentrykit/T-1")
        self.assertEqual(worktree.new(self.root, "T-1", cfg=self.cfg), p)

    def test_rm_refuses_dirty_then_force(self):
        p = worktree.new(self.root, "T-2", cfg=self.cfg)
        (p / "app.txt").write_text("changed\n")
        with self.assertRaises(worktree.GitError):
            worktree.remove(self.root, "T-2", cfg=self.cfg)
        worktree.remove(self.root, "T-2", cfg=self.cfg, force=True)
        self.assertFalse(p.exists())
        self.assertEqual(worktree.remove(self.root, "T-2", cfg=self.cfg), "none")

    def test_prune_only_merged_clean_idle_unused(self):
        merged = worktree.new(self.root, "T-3", cfg=self.cfg, setup=False)
        busy = worktree.new(self.root, "T-4", cfg=self.cfg, setup=False)
        unmerged = worktree.new(self.root, "T-5", cfg=self.cfg, setup=False)
        self.r.commit_on(unmerged, "x.txt", "x\n")
        res = dict(worktree.prune(self.root, cfg=self.cfg, idle_hours=0, cwds={str(busy)}))
        self.assertEqual(res[str(merged)], "removed")
        self.assertIn("process", res[str(busy)])
        self.assertIn("not merged", res[str(unmerged)])
        self.assertFalse(merged.exists())
        self.assertTrue(busy.exists() and unmerged.exists())
        res = dict(worktree.prune(self.root, cfg=self.cfg, idle_hours=99, cwds=set()))
        self.assertIn("active", res[str(busy)])


class SlotsTest(unittest.TestCase):
    def setUp(self):
        self.r = TempRepo("[limits]\nheavy_slots = 2\ngate_slots = 1\nmem_floor_gb = 0\n")
        self.root = self.r.root
        self.cfg = load_config(self.root)

    def tearDown(self):
        self.r.cleanup()

    def test_bounded_and_exit_code(self):
        self.assertEqual(slots.run_in_slot(self.root, "heavy", [sys.executable, "-c", "raise SystemExit(7)"],
                                           cfg=self.cfg), 7)
        active, peak, lock = [0], [0], threading.Lock()

        def job():
            with slots.acquire(self.root, "heavy", self.cfg):
                with lock:
                    active[0] += 1
                    peak[0] = max(peak[0], active[0])
                time.sleep(0.4)
                with lock:
                    active[0] -= 1

        ts = [threading.Thread(target=job) for _ in range(4)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(peak[0], 2)

    def test_wait_max_and_status(self):
        with slots.acquire(self.root, "gate", self.cfg, label="merge T-9"):
            st = slots.status(self.root, self.cfg)["gate"]
            self.assertEqual(st["holders"][0]["label"], "merge T-9")
            rc = slots.run_in_slot(self.root, "gate", "true", cfg=self.cfg, wait_max=0.5)
            self.assertEqual(rc, 125)
        self.assertEqual(slots.status(self.root, self.cfg)["gate"]["holders"], [])

    def test_priority_jumps_queue(self):
        order = []
        hold = threading.Event()

        def holder():
            with slots.acquire(self.root, "gate", self.cfg):
                hold.wait(3)

        def waiter(name, prio):
            with slots.acquire(self.root, "gate", self.cfg, priority=prio):
                order.append(name)

        # acquire() is keyed by pid, so run waiters as separate processes
        h = threading.Thread(target=holder)
        h.start()
        time.sleep(0.2)
        code = ("import sys,os;from pathlib import Path;from agentrykit import slots;"
                "from agentrykit._ccommon import load_config;r=Path(sys.argv[1]);"
                "c=load_config(r)\nwith slots.acquire(r,'gate',c,priority=int(sys.argv[2])):"
                "open(sys.argv[3],'a').write(sys.argv[4]+'\\n')")
        out = self.r.base / "order.txt"
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]))
        low = subprocess.Popen([sys.executable, "-c", code, str(self.root), "0", str(out), "low"], env=env)
        time.sleep(0.4)
        high = subprocess.Popen([sys.executable, "-c", code, str(self.root), "5", str(out), "high"], env=env)
        time.sleep(0.4)
        hold.set()
        h.join()
        low.wait(10)
        high.wait(10)
        self.assertEqual(out.read_text().split(), ["high", "low"])

    def test_max_hold_kills_own_group(self):
        marker = self.r.base / "child.pid"
        cmd = f"sleep 30 & echo $! > {marker}; wait"
        t0 = time.monotonic()
        rc = slots.run_in_slot(self.root, "heavy", cmd, cfg=self.cfg, max_hold=0.5)
        self.assertEqual(rc, 124)
        self.assertLess(time.monotonic() - t0, 10)
        pid = int(marker.read_text())
        time.sleep(0.2)
        alive = True
        try:
            os.kill(pid, 0)
            alive = Path(f"/proc/{pid}/stat").read_text().split()[2] != "Z"
        except ProcessLookupError:
            alive = False
        self.assertFalse(alive, "grandchild left running")

    def test_cli_run(self):
        from agentrykit.cli import main
        cwd = os.getcwd()
        try:
            os.chdir(self.root)
            self.assertEqual(main(["slot", "run", "--kind", "heavy", "--", "sh", "-c", "exit 3"]), 3)
            self.assertEqual(main(["slot", "status"]), 0)
        finally:
            os.chdir(cwd)


if __name__ == "__main__":
    unittest.main()
