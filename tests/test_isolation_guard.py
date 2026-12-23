"""The suite's 'reached the real machine' guard counts only tmux sessions a test could have made (started
in a temp folder); a real project opened by someone else mid-run is not a leak."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import suite_guard


class RealSessionFilterTest(unittest.TestCase):
    def sessions(self, lines):
        out = subprocess.CompletedProcess([], 0, stdout="".join(f"{n}\t{p}\n" for n, p in lines), stderr="")
        with mock.patch.object(suite_guard.subprocess, "run", return_value=out):
            return suite_guard._real_kit_sessions()

    def test_only_sessions_started_in_a_temp_folder_count(self):
        tmp = tempfile.gettempdir()
        got = self.sessions([
            ("agentrykit-claude-ping-bot-1a2b3c4d", "/home/someone/projects/claude-ping-bot"),  # a real project
            ("agentrykit-home", os.path.expanduser("~/.local/state/agentrykit/home")),           # the real Home
            ("agentrykit-leak-0123abcd", f"{tmp}/pytest-of-x/pytest-1/test_a0/repo"),             # a test's
            ("agentrykit-agentrykit-0123abcd", os.getcwd()),                                      # the checkout
            ("work", f"{tmp}/x"),                                                                 # not the kit's
        ])
        self.assertEqual(got, {"agentrykit-leak-0123abcd"})

    def test_a_folder_that_only_shares_a_prefix_is_not_a_temp_folder(self):
        tmp = tempfile.gettempdir().rstrip("/")
        self.assertEqual(self.sessions([("agentrykit-x", f"{tmp}-other/repo")]), set())


class RealDirsTest(unittest.TestCase):
    def test_a_checkout_in_the_state_folder_is_writable_and_its_neighbours_are_not(self):
        """A merge train runs in <state dir>/train-wt: pytest's own cache there was refused, so every train failed."""
        with mock.patch.multiple(suite_guard, REAL_DIRS=("/r/state/agentrykit",), CHECKOUT="/r/state/agentrykit/p/train-wt"):
            self.assertFalse(suite_guard._in_real_dir("/r/state/agentrykit/p/train-wt"))
            self.assertFalse(suite_guard._in_real_dir("/r/state/agentrykit/p/train-wt/.pytest_cache/x"))
            for p in ("/r/state/agentrykit/p/board/T-1.md", "/r/state/agentrykit/p/train-wt-1/x"):
                self.assertTrue(suite_guard._in_real_dir(p), p)


if __name__ == "__main__":
    unittest.main()
