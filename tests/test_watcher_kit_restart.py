"""A running watcher restarts itself on the new code when the kit's commit moves: between ticks, never
while the owner uses the top pane, never onto a commit that does not import. It is never started from nothing."""
from __future__ import annotations

import contextlib
import io
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from c_helpers import TempRepo, sh  # noqa: E402

from agentrykit import watcher as W  # noqa: E402

GOOD = '[schedule]\nquiet_hours = ""\n[watch]\ndispatch = false\n[lead]\nmode = "none"\n'


class TestKitRestart(unittest.TestCase):
    def setUp(self):
        self.r = TempRepo(GOOD)
        self.root = self.r.root
        self.kit = self.r.base / "kit"                 # a stand-in kit clone: only its HEAD matters here
        (self.kit / "agentrykit").mkdir(parents=True)
        (self.kit / "agentrykit" / "__init__.py").write_text("")
        sh("git init -q -b main && git config user.email t@example.invalid && git config user.name t"
           " && git config commit.gpgsign false && git add -A && git commit -qm k1", self.kit)
        old = os.environ.get("AGENTRYKIT_KIT_DIR")
        os.environ["AGENTRYKIT_KIT_DIR"] = str(self.kit)
        self.addCleanup(lambda: os.environ.__setitem__("AGENTRYKIT_KIT_DIR", old) if old is not None
                        else os.environ.pop("AGENTRYKIT_KIT_DIR", None))

    def tearDown(self):
        self.r.cleanup()

    def _land(self, *_a, **_kw):
        sh("git commit -q --allow-empty -m fix", self.kit)

    def _run(self, ticks, **patches):
        err, seen = io.StringIO(), []

        def once(root, cfg, **kw):
            seen.append(1)
            if len(seen) == 1:
                self._land()                           # a kit fix lands while the first tick runs

        with contextlib.ExitStack() as st:
            st.enter_context(mock.patch.object(W, "run_once", patches.pop("run_once", once)))
            for name, m in patches.items():
                st.enter_context(mock.patch.object(W, name, m))
            st.enter_context(contextlib.redirect_stderr(err))
            code = W.run(self.root, interval=0.01, max_ticks=ticks, dispatch=False)
        return code, len(seen), err.getvalue()

    def test_a_moved_kit_restarts_before_the_next_tick(self):
        code, ticks, err = self._run(5)
        self.assertEqual(code, W.RESTART)
        self.assertEqual(ticks, 1, "the old code does not run another tick")
        self.assertIn("restarting on the new code", err)
        self.assertIsNone(W.running_pid(self.root), "the lock is let go for the new code to take")

    def test_an_unmoved_kit_keeps_running(self):
        code, ticks, _ = self._run(3, run_once=lambda root, cfg, **kw: None)
        self.assertEqual(code, 0)

    def test_it_waits_while_the_owner_uses_the_top_pane(self):
        code, ticks, _ = self._run(3, lead_pane=lambda cfg: "%7",
                                   owner_active=lambda pane, q: "the owner used this pane 2 s ago")
        self.assertEqual((code, ticks), (0, 3))

    def test_a_commit_that_does_not_import_is_not_taken(self):
        (self.kit / "agentrykit" / "watcher.py").write_text("raise SystemExit('broken')\n")
        code, ticks, err = self._run(4, _kit_path=lambda: str(self.kit))
        self.assertEqual((code, ticks), (0, 4), "it stays on the old code")
        self.assertEqual(err.count("does not import"), 1, "said once, not every tick")

    def test_a_kit_that_is_not_a_clone_never_restarts(self):
        os.environ["AGENTRYKIT_KIT_DIR"] = str(self.r.base / "not-a-clone")
        self.assertEqual(W.kit_head(), "")
        self.assertFalse(W.restart_due("", None, {}))

    def _tick(self, land):
        """The machine ticker's loop, 4 passes at most, `land` run in the first one. Returns (exec calls, passes)."""
        from agentrykit import home_tick as HT
        seen = []

        def tick(*_a, **_kw):
            seen.append(1)
            if len(seen) == 1:
                land()

        with mock.patch.object(HT, "tick", tick), mock.patch.object(HT, "_idle"), \
                mock.patch.object(HT, "_pid_file", return_value=self.r.base / "tick.pid"), \
                mock.patch.object(HT.os, "execv") as ex, contextlib.redirect_stderr(io.StringIO()):
            HT.run(interval=0.01, max_ticks=4)
        return ex.call_args_list, len(seen)

    def test_the_machine_ticker_restarts_on_a_moved_kit(self):
        """Only the watchers did; the ticker typed into Home with the code of the evening before."""
        calls, passes = self._tick(self._land)
        self.assertEqual(passes, 1)
        self.assertEqual([c.args[1][1:] for c in calls], [["-m", "agentrykit.home_tick"]])
        self.assertEqual(self._tick(lambda: None), ([], 4))

        def broken():
            (self.kit / "agentrykit" / "watcher.py").write_text("raise SystemExit('broken')\n")
            self._land()
        with mock.patch.object(W, "_kit_path", lambda: str(self.kit)):
            self.assertEqual(self._tick(broken), ([], 4), "it stays on the old code")

    def test_the_machine_ticker_outlives_a_failed_check(self):
        with mock.patch.object(W, "restart_due", side_effect=OSError("no")):
            self.assertEqual(self._tick(self._land), ([], 4))

    def test_a_restart_execs_the_watcher_in_place(self):
        a = mock.Mock(watch_cmd="run", interval=None)
        with mock.patch.object(W, "repo_root", return_value=self.root), \
                mock.patch.object(W, "run", return_value=W.RESTART), mock.patch.object(W.os, "execv") as ex:
            W._cmd_watch(a)
        argv = ex.call_args.args[1]
        self.assertEqual(argv[1:], ["-m", "agentrykit", "watch", "run"], "the same pid runs the new code")


if __name__ == "__main__":
    unittest.main()
