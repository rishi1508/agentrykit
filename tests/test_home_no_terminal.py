"""Bare `ak` (Home) without a terminal starts nothing (P2 lifecycle): no ticker, no web page, no chat."""
import argparse
import contextlib
import io
import os
import unittest
from unittest import mock

from agentrykit import home as H


class NoTerminalTest(unittest.TestCase):
    def run_cmd(self, tty: bool, **ns):
        err = io.StringIO()
        a = argparse.Namespace(**{"action": "up", "no_attach": False, **ns})
        with mock.patch.object(H, "up", return_value=["started"]) as up, \
                mock.patch.object(H, "attach", return_value=0) as attach, \
                mock.patch.object(H, "_has_terminal", return_value=tty), \
                contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            rc = H._cmd(a)
        return rc, up, attach, err.getvalue()

    def test_without_a_terminal_nothing_is_started(self):
        rc, up, attach, err = self.run_cmd(False)
        self.assertEqual(rc, 2)
        up.assert_not_called()
        attach.assert_not_called()
        self.assertIn("nothing was started", err)
        self.assertIn("ak home up --no-attach", err)

    def test_no_attach_still_starts_it_in_the_background(self):
        rc, up, attach, _ = self.run_cmd(False, no_attach=True)
        self.assertEqual(rc, 0)
        up.assert_called_once()
        attach.assert_not_called()

    def test_with_a_terminal_it_starts_and_attaches(self):
        rc, up, attach, _ = self.run_cmd(True)
        self.assertEqual(rc, 0)
        up.assert_called_once()
        attach.assert_called_once()

    def test_a_terminal_is_a_tty_on_both_ends_or_tmux(self):
        with mock.patch.dict(os.environ, {"TMUX": "/tmp/x,1,0"}):
            self.assertTrue(H._has_terminal())
        with mock.patch.dict(os.environ), mock.patch("sys.stdin") as i:
            os.environ.pop("TMUX", None)
            i.isatty.return_value = False
            self.assertFalse(H._has_terminal())


if __name__ == "__main__":
    unittest.main()
