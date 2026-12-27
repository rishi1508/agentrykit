import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import board as B
from agentrykit import up as U
from agentrykit.cli import build_parser


class UpTest(unittest.TestCase):
    def calls(self, **kw):
        seen = []

        def run(argv):
            seen.append(argv)
            return kw.get("rc", {}).get(argv[0] + (" ".join(argv[1:]) and " " + " ".join(argv[1:])), 0)

        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            rc = U.up(no_attach=kw.get("no_attach", False), run=run, watcher=lambda r, c: "w")
        return rc, seen

    def test_order_and_attach(self):
        rc, seen = self.calls()
        self.assertEqual(rc, 0)
        self.assertEqual(seen, [["cockpit", "up", "--no-attach"], ["dispatch"], ["cockpit", "up"]])

    def test_no_attach(self):
        rc, seen = self.calls(no_attach=True)
        self.assertEqual(seen, [["cockpit", "up", "--no-attach"], ["dispatch"]])

    def test_cockpit_failure_stops(self):
        rc, seen = self.calls(rc={"cockpit up --no-attach": 2})
        self.assertEqual((rc, seen), (2, [["cockpit", "up", "--no-attach"]]))

    def test_default_watcher_is_watcher_start(self):
        from unittest import mock
        from agentrykit import watcher as W
        with mock.patch.object(W, "start", return_value="started the watcher (pid 7)") as st:
            self.assertEqual(U.start_watcher("ROOT", {}), "started the watcher (pid 7)")
        st.assert_called_once_with("ROOT")

    def test_no_own_tmux_window(self):
        import inspect
        self.assertNotIn("new-window", inspect.getsource(U))

    def test_status(self):
        import os
        import tempfile
        from pathlib import Path
        from unittest import mock
        from agentrykit import board as B
        from agentrykit import launch as L
        from agentrykit import watcher as W
        from agentrykit.cli import main
        with tempfile.TemporaryDirectory() as d:
            env = {"AGENTRYKIT_ROOT": str(Path(d) / "acme-app"), "AGENTRYKIT_STATE_DIR": str(Path(d) / "state")}
            Path(env["AGENTRYKIT_ROOT"]).mkdir()
            with mock.patch.dict(os.environ, env):
                b = B.Board(B.kit_state_dir(Path(env["AGENTRYKIT_ROOT"])))
                b.add("developer", "first")
                b.add("developer", "second", status="blocked")
                out = io.StringIO()
                with mock.patch.object(L, "has_session", return_value=False), \
                        mock.patch.object(W, "running_pid", return_value=None), contextlib.redirect_stdout(out):
                    self.assertEqual(main(["status"]), 0)
        text = out.getvalue()
        for want in (": down", "queued 1", "blocked 1", "workers 0/", "(none)", "second", "watcher not running"):
            self.assertIn(want, text)

    def down(self, stopper, rc=0):
        seen, out, err = [], io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            with tempfile.TemporaryDirectory() as d, mock.patch.object(B, "kit_state_dir", return_value=Path(d)):
                code = U.down(run=lambda argv: seen.append(argv) or rc, stopper=stopper)
                self.closed = U.closed_at(Path(d))
                U.opened(Path(d))
                self.assertIsNone(U.closed_at(Path(d)))
        return code, seen, out.getvalue(), err.getvalue()

    def test_down_closes_cockpit_then_stops_watcher(self):
        order = []
        code, seen, out, _ = self.down(lambda root: order.append("stop") or "stopped the watcher (pid 9)")
        self.assertEqual((code, seen), (0, [["cockpit", "down"]]))
        self.assertIn("stopped the watcher", out)
        self.assertEqual(order, ["stop"])
        self.assertIsNotNone(self.closed, "the machine ticker leaves it closed")
        self.down(lambda root: "watcher not running", rc=1)
        self.assertIsNone(self.closed, "the cockpit did not close")

    def test_down_when_nothing_runs_is_fine(self):
        self.assertEqual(self.down(lambda root: "watcher not running")[0], 0)

    def test_down_reports_a_watcher_that_will_not_stop(self):
        self.assertEqual(self.down(lambda root: "watcher (pid 3) did not stop within 10s")[0], 1)

    def test_down_survives_a_stop_error(self):
        def boom(root):
            raise OSError("nope")
        code, seen, _, err = self.down(boom)
        self.assertEqual((code, seen), (1, [["cockpit", "down"]]))
        self.assertIn("nope", err)

    def test_registered_down(self):
        a = build_parser().parse_args(["down"])
        self.assertIs(a.func, U._cmd_down)

    def test_registered(self):
        a = build_parser().parse_args(["up", "--no-attach"])
        self.assertTrue(a.no_attach)


if __name__ == "__main__":
    unittest.main()
