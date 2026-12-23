"""The 'gate red' alert said `ak merge --log`, which did not exist. A red gate's event now names its log,
and `ak merge --log` prints that log's path and pytest's failure summary, never the newest (maybe running) log."""
import contextlib
import io
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from agentrykit import merge, worktree
from agentrykit._ccommon import load_config, log_event, read_events
from agentrykit.cli import main
from c_helpers import TempRepo

# a gate that prints like pytest -q and fails when BROKEN is in the tree
GATE = """import os, sys
print("." * 72 + " [ 23%]")
if os.path.exists("BROKEN"):
    print("=" * 10 + " FAILURES " + "=" * 10)
    print("E   AssertionError: 2 != 0")
    print("FAILED tests/test_x.py::T::test_y")
    sys.exit(1)
print("1 passed")
"""


class MergeLogTest(unittest.TestCase):
    def setUp(self):
        self.r = TempRepo()
        self.addCleanup(self.r.cleanup)      # last, once the test has left the folder
        script = Path(tempfile.mkdtemp()) / "gate.py"
        self.addCleanup(shutil.rmtree, script.parent, True)
        script.write_text(GATE)
        self.r.write_config(f'[commands]\ngate = "python3 {script}"\n[worktree]\ndir = "../wt"\n')
        self.root = self.r.root
        self.cfg = load_config(self.root)
        cwd = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, cwd)

    def ak_log(self, *extra) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["merge", "--log", *extra])
        return code, out.getvalue(), err.getvalue()

    def red(self, t: str) -> Path:
        w = worktree.new(self.root, t, cfg=self.cfg)
        self.r.commit_on(w, "BROKEN", "x\n")
        res = merge.merge_one(self.root, w, cfg=self.cfg)
        self.assertEqual(res.code, merge.RED, res.message)
        ev = [e for e in read_events(self.root) if e["kind"] == "gate_failed"][-1]
        log = Path(ev["log"])
        self.assertIn(str(log), res.message)          # the red result names the log too
        return log

    def test_red_gate_event_names_its_log_and_the_log_holds_the_failures(self):
        log = self.red("T-1")
        text = log.read_text()
        self.assertIn(" FAILURES ", text)
        self.assertIn("FAILED tests/test_x.py::T::test_y", text)

    def test_ak_merge_log_prints_the_red_gates_failures_not_the_newest_log(self):
        log = self.red("T-1")
        (log.parent / "gate-T-1-99999999-999999.log").write_text("." * 72 + " [ 23%]\n")   # a retry, still running
        code, out, err = self.ak_log()
        self.assertEqual(code, merge.OK, err)
        self.assertEqual(out.splitlines()[0], str(log))
        self.assertIn(" FAILURES ", out)
        self.assertIn("FAILED tests/test_x.py::T::test_y", out)
        self.assertNotIn("[ 23%]", out)                # the summary, not the progress dots

    def test_ticket_filter_and_nothing_on_record(self):
        code, _, err = self.ak_log()
        self.assertEqual(code, merge.CANNOT)
        self.assertIn("no red gate on record", err)
        log = self.red("T-1")
        log_event(self.root, "gate_failed", tickets=["T-2"], rc=1, log=str(log.parent / "gone.log"))
        code, out, _ = self.ak_log("--ticket", "T-1")
        self.assertEqual((code, out.splitlines()[0]), (merge.OK, str(log)))
        code, _, err = self.ak_log()                   # the newest red's log is missing: say so, no traceback
        self.assertEqual(code, merge.CANNOT)
        self.assertIn("gone.log", err)

    def test_the_alert_command_parses(self):
        from agentrykit import watcher
        src = Path(watcher.__file__).read_text()
        self.assertIn("→ ak merge --log", src)
        self.assertEqual(self.ak_log()[0], merge.CANNOT)   # runs (no argparse exit 2), just nothing red yet


class FailureSummaryTest(unittest.TestCase):
    def test_starts_at_failures_and_falls_back_to_the_tail(self):
        text = "\n".join(["." * 72 + " [ 50%]"] * 5 + ["===== FAILURES =====", "E boom", "1 failed"])
        self.assertEqual(merge.failure_summary(text), "===== FAILURES =====\nE boom\n1 failed")
        self.assertEqual(merge.failure_summary("\n".join(str(i) for i in range(100)), lines=3), "97\n98\n99")


if __name__ == "__main__":
    unittest.main()
