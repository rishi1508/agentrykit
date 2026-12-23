"""A bisect half runs only the tests that failed in the red run above it plus the test files its own tickets
changed (commands.gate_bisect, {files}), not the train's whole gate again. Without gate_bisect, or when the red log
names no failed test, a half runs the train's gate tier as before."""
import tempfile
import unittest
from pathlib import Path

from agentrykit import merge, worktree
from agentrykit._ccommon import load_config
from c_helpers import TempRepo, sh

# Red while bad.flag is in the checkout; prints a pytest-style summary line naming the failed test.
RED = "if [ -f bad.flag ]; then echo 'FAILED tests/test_a.py::test_x - boom'; exit 1; fi"


class Base(unittest.TestCase):
    bisect = f'gate_bisect = "echo bisect {{files}} >> RAN; {RED}"'
    gate = f'gate = "echo full >> RAN; {RED}"'

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ran = Path(self.tmp.name) / "ran.log"
        cfg = (f'[commands]\n{self.gate}\n{self.bisect}\n[worktree]\ndir = "../wt"\n').replace("RAN", str(self.ran))
        self.r = TempRepo(cfg)
        self.root = self.r.root
        self.cfg = load_config(self.root)

    def tearDown(self):
        self.r.cleanup()
        self.tmp.cleanup()

    def wt(self, t, files):
        w = worktree.new(self.root, t, cfg=self.cfg)
        for name, text in files.items():
            (w / name).parent.mkdir(parents=True, exist_ok=True)
            (w / name).write_text(text)
        sh("git add -A && git commit -qm work", w)
        return w

    def runs(self):
        return self.ran.read_text().splitlines() if self.ran.exists() else []

    def three(self):
        self.wt("T-2", {"bad.flag": "x\n", "tests/test_b.py": "b\n", "b.py": "b\n"})
        self.wt("T-1", {"tests/test_a.py": "a\n", "a.py": "a\n"})
        self.wt("T-3", {"c.py": "c\n"})
        return merge.merge_train(self.root, ["T-2", "T-1", "T-3"], cfg=self.cfg)


class BisectSelect(Base):

    def test_halves_run_the_failed_tests_plus_their_own_tests(self):
        res = self.three()
        self.assertEqual(res.merged, ["T-1", "T-3"], res.message)
        self.assertEqual(res.failed, ["T-2"])
        self.assertEqual(self.runs(), [
            "full",                                         # the whole train: red, tests/test_a.py::test_x failed
            "bisect tests/test_b.py",                       # T-2 alone: test_a.py is T-1's, not in this half
            "bisect tests/test_a.py",                       # T-1's own test file holds the failed test
        ])

    def test_a_failed_test_already_on_main_runs_in_every_half(self):
        merge.merge_one(self.root, self.wt("T-0", {"tests/test_a.py": "a\n"}), cfg=self.cfg)
        self.wt("T-1", {"bad.flag": "x\n"})
        self.wt("T-2", {"c.py": "c\n"})
        res = merge.merge_train(self.root, ["T-1", "T-2"], cfg=self.cfg)
        self.assertEqual((res.merged, res.failed), (["T-2"], ["T-1"]), res.message)
        self.assertEqual(self.runs()[-2:], ["bisect tests/test_a.py::test_x", "bisect tests/test_a.py::test_x"])


class NoFailedTestNamed(Base):
    gate = 'gate = "echo full >> RAN; test ! -f bad.flag"'

    def test_a_red_log_naming_no_test_runs_the_full_tier_in_the_halves(self):
        self.three()
        self.assertEqual(self.runs(), ["full"] * 3)


class BisectOff(Base):
    bisect = ""

    def test_without_gate_bisect_halves_run_the_train_tier(self):
        res = self.three()
        self.assertEqual(res.merged, ["T-1", "T-3"], res.message)
        self.assertEqual(self.runs(), ["full"] * 3)


class FailedTests(unittest.TestCase):

    def test_pytest_vitest_and_jest_failures_are_read_from_the_log(self):
        log = ("\x1b[31mFAILED tests/test_a.py::test_x[1-2] - assert 1 == 2\x1b[0m\n"
               "ERROR tests/test_b.py - ImportError\n"
               "FAILED tests/test_a.py::test_x[1-2] - again\n"
               " FAIL  src/x.test.ts > suite > case\n"
               "FAIL src/y.spec.js\n"
               "12 failed, 3 passed\nFAILED (errors=1)\n")
        self.assertEqual(merge.failed_test_names(log), ["tests/test_a.py::test_x[1-2]", "tests/test_b.py",
                                                   "src/x.test.ts", "src/y.spec.js"])

    def test_test_files_are_told_by_name(self):
        self.assertEqual([f for f in ["a.py", "tests/test_a.py", "x_test.go", "src/x.test.tsx", "b.spec.js",
                                      "docs/testing.md", "src/__tests__/util.ts", "conftest.py"]
                          if merge.is_test_file(f)],
                         ["tests/test_a.py", "x_test.go", "src/x.test.tsx", "b.spec.js", "src/__tests__/util.ts"])


if __name__ == "__main__":
    unittest.main()
