"""A docs-only branch lands through the fast lane (no gate run, no wait behind gate runs), and
--priority reorders the gate queue: higher goes first, default 0."""
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import merge, slots, worktree
from agentrykit._ccommon import load_config, read_events
from c_helpers import TempRepo, sh

CFG = '''
[commands]
gate = "test ! -e BROKEN"
[worktree]
dir = "../wt"
'''


def commit(wt: Path, files: dict) -> None:
    for name, text in files.items():
        (wt / name).parent.mkdir(parents=True, exist_ok=True)
        (wt / name).write_text(text)
    sh("git add -A && git commit -qm work", wt)


def queued(root: Path, n: int, timeout: float = 20) -> dict:
    """Wait for n gate waiters; returns the status that showed them."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        st = slots.status(root)
        if len(st["gate"]["waiting"]) >= n:
            return st
        time.sleep(0.05)
    raise AssertionError(f"{n} waiter(s) never queued")


class Base(unittest.TestCase):
    config = CFG

    def setUp(self):
        self.r = TempRepo(self.config)
        self.root = self.r.root
        self.cfg = load_config(self.root)
        p = mock.patch.object(slots, "POLL", 0.05)
        p.start()
        self.addCleanup(p.stop)

    def tearDown(self):
        self.r.cleanup()

    def wt(self, t, files):
        w = worktree.new(self.root, t, cfg=self.cfg)
        commit(w, files)
        return w

    def merged_events(self):
        return [e for e in read_events(self.root) if e.get("kind") == "merged"]


class FastLane(Base):
    config = CFG.replace('"test ! -e BROKEN"', '"false"')     # any gate run is red

    def test_docs_only_lands_without_the_gate(self):
        w = self.wt("T-1", {"docs/guide.md": "g\n", "README.md": "r\n"})
        res = merge.merge_one(self.root, w, cfg=self.cfg)
        self.assertEqual(res.code, merge.OK, res.message)
        self.assertEqual(res.gate_runs, 0)
        self.assertIn("fast lane", res.message)
        self.assertEqual(sh("git rev-parse main", self.root), sh("git rev-parse HEAD", w))
        self.assertTrue((self.root / "docs" / "guide.md").exists())
        self.assertTrue(self.merged_events()[-1].get("fast_lane"))

    def test_a_code_file_means_the_gate_runs(self):
        w = self.wt("T-1", {"docs/guide.md": "g\n", "app.py": "x\n"})
        res = merge.merge_one(self.root, w, cfg=self.cfg)
        self.assertEqual(res.code, merge.RED, res.message)
        self.assertEqual(res.gate_runs, 1)

    def test_star_md_is_the_top_folder_only(self):
        w = self.wt("T-1", {"src/notes.md": "n\n"})
        self.assertEqual(merge.merge_one(self.root, w, cfg=self.cfg).code, merge.RED)

    def test_a_gate_input_never_takes_the_fast_lane(self):
        self.r.write_config(CFG.replace('"test ! -e BROKEN"', '"sh docs/gate.sh"'))
        sh("git add -A && git commit -qm cfg", self.root)
        cfg = load_config(self.root)
        w = worktree.new(self.root, "T-1", cfg=cfg)
        commit(w, {"docs/gate.sh": "exit 1\n"})
        res = merge.merge_one(self.root, w, cfg=cfg)
        self.assertEqual(res.code, merge.RED, res.message)

    def test_the_project_lists_its_own_paths(self):
        self.r.write_config(self.config + '[merge]\nfast_lane_paths = ["evals/**"]\n')
        sh("git add -A && git commit -qm cfg", self.root)
        cfg = load_config(self.root)
        w = worktree.new(self.root, "T-1", cfg=cfg)
        commit(w, {"evals/case.json": "{}\n"})
        self.assertEqual(merge.merge_one(self.root, w, cfg=cfg).code, merge.OK)
        w2 = worktree.new(self.root, "T-2", cfg=cfg)
        commit(w2, {"README.md": "r\n"})
        self.assertEqual(merge.merge_one(self.root, w2, cfg=cfg).code, merge.RED)

    def test_it_does_not_wait_behind_a_gate_run(self):
        w = self.wt("T-1", {"docs/a.md": "a\n"})
        with slots.acquire(self.root, "gate", self.cfg, label="a long gate"):
            res = merge.merge_one(self.root, w, cfg=self.cfg, wait_max=2)
        self.assertEqual(res.code, merge.OK, res.message)

    def test_a_conflict_still_goes_back(self):
        w = self.wt("T-1", {"README.md": "mine\n"})
        commit(self.root, {"README.md": "theirs\n"})
        from agentrykit import ownerstate
        ownerstate.record_main(self.root, sh("git rev-parse main", self.root))
        res = merge.merge_one(self.root, w, cfg=self.cfg)
        self.assertEqual(res.code, merge.CONFLICT, res.message)


class GateRace(Base):
    def test_a_fast_lane_landing_during_a_gate_run_does_not_cost_a_second_gate_run(self):
        code = self.wt("T-1", {"app.py": "x\n"})
        docs = self.wt("T-2", {"docs/a.md": "a\n"})
        real = merge.gate_run
        side = []

        def gate_run(*a, **kw):
            if not side:
                side.append(merge.merge_one(self.root, docs, cfg=self.cfg))
            return real(*a, **kw)
        with mock.patch.object(merge, "gate_run", gate_run):
            res = merge.merge_one(self.root, code, cfg=self.cfg)
        self.assertEqual(side[0].code, merge.OK, side[0].message)
        self.assertEqual(res.code, merge.OK, res.message)
        self.assertEqual(res.gate_runs, 1)
        self.assertTrue((self.root / "docs" / "a.md").exists() and (self.root / "app.py").exists())

    def land_during_gate(self, files):
        """gate_run that lands `files` on main (as another merge would) during the first gate run."""
        real = merge.gate_run
        side = []

        def gate_run(*a, **kw):
            if not side:
                commit(self.root, files)
                from agentrykit import ownerstate
                ownerstate.record_main(self.root, sh("git rev-parse main", self.root))
                side.append(1)
            return real(*a, **kw)
        return mock.patch.object(merge, "gate_run", gate_run)

    def test_a_code_landing_on_the_same_file_during_a_gate_run_still_means_gate_again(self):
        commit(self.root, {"app.py": "".join(f"{i}\n" for i in range(10))})
        code = self.wt("T-1", {"app.py": "top\n" + "".join(f"{i}\n" for i in range(1, 10))})
        with self.land_during_gate({"app.py": "".join(f"{i}\n" for i in range(9)) + "end\n"}):
            res = merge.merge_one(self.root, code, cfg=self.cfg)
        self.assertEqual(res.code, merge.OK, res.message)
        self.assertEqual(res.gate_runs, 2)
        self.assertEqual((self.root / "app.py").read_text().splitlines()[::9], ["top", "end"])

    def test_a_code_landing_on_other_files_during_a_gate_run_lands_without_a_second_run(self):
        code = self.wt("T-1", {"app.py": "x\n"})
        with self.land_during_gate({"other.py": "o\n"}):
            res = merge.merge_one(self.root, code, cfg=self.cfg)
        self.assertEqual(res.code, merge.OK, res.message)
        self.assertEqual(res.gate_runs, 1)
        self.assertTrue((self.root / "other.py").exists() and (self.root / "app.py").exists())

    def test_a_train_lands_when_main_moved_on_none_of_its_files(self):
        self.wt("T-1", {"a.py": "a\n"})
        self.wt("T-2", {"b.py": "b\n"})
        with self.land_during_gate({"other.py": "o\n"}):
            res = merge.merge_train(self.root, ["T-1", "T-2"], cfg=self.cfg)
        self.assertEqual(res.code, merge.OK, res.message)
        self.assertEqual(sorted(res.merged), ["T-1", "T-2"])
        self.assertTrue(all((self.root / f).exists() for f in ("a.py", "b.py", "other.py")))
        self.assertTrue(any(e.get("kind") == "main_moved_apart" for e in read_events(self.root)))

    def test_a_train_is_refused_when_main_moved_on_one_of_its_files(self):
        commit(self.root, {"a.py": "".join(f"{i}\n" for i in range(10))})
        self.wt("T-1", {"a.py": "top\n" + "".join(f"{i}\n" for i in range(1, 10))})
        self.wt("T-2", {"b.py": "b\n"})
        with self.land_during_gate({"a.py": "".join(f"{i}\n" for i in range(9)) + "end\n"}):
            res = merge.merge_train(self.root, ["T-1", "T-2"], cfg=self.cfg)
        self.assertNotEqual(res.code, merge.OK, res.message)
        self.assertIn("moved", res.message)
        self.assertFalse((self.root / "b.py").exists())


class Priority(Base):
    def test_slots_higher_priority_goes_first(self):
        order = []

        def wait(name, prio):
            with slots.acquire(self.root, "gate", self.cfg, priority=prio, label=name):
                order.append(name)
        with slots.acquire(self.root, "gate", self.cfg, label="holder"):
            a = threading.Thread(target=wait, args=("early p0", 0))
            a.start()
            queued(self.root, 1)
            b = threading.Thread(target=wait, args=("late p5", 5))
            b.start()
            queued(self.root, 2)
        a.join(20)
        b.join(20)
        self.assertEqual(order, ["late p5", "early p0"])

    def test_ak_merge_priority_reorders_the_queue(self):
        w1 = self.wt("T-1", {"one.py": "1\n"})
        w2 = self.wt("T-2", {"two.py": "2\n"})
        self.cfg.setdefault("merge", {})["batch"] = False    # one gate each, so the order shows (they are batched otherwise)
        out = {}

        def go(name, w, prio):
            out[name] = merge.merge_one(self.root, w, cfg=self.cfg, priority=prio)
        with slots.acquire(self.root, "gate", self.cfg, label="holder"):
            a = threading.Thread(target=go, args=("T-1", w1, 0))
            a.start()
            queued(self.root, 1)
            b = threading.Thread(target=go, args=("T-2", w2, 3))
            b.start()
            queued(self.root, 2)
        a.join(60)
        b.join(60)
        self.assertEqual([r.code for r in out.values()], [merge.OK, merge.OK], [r.message for r in out.values()])
        self.assertEqual([e["tickets"] for e in self.merged_events()], [["T-2"], ["T-1"]])

    def test_status_says_higher_goes_first(self):
        with slots.acquire(self.root, "gate", self.cfg, label="holder"):
            def wait():
                with slots.acquire(self.root, "gate", self.cfg):
                    pass
            t = threading.Thread(target=wait)
            t.start()
            text = "\n".join(slots.status_lines(queued(self.root, 1)))
        t.join(20)
        self.assertIn("higher goes first, default 0", text)


if __name__ == "__main__":
    unittest.main()
