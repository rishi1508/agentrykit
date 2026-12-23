"""A long TMUX_TMPDIR makes tmux fail; doctor and status say so, dispatch keeps the error on the ticket."""
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import board as B
from agentrykit import cockpit as K
from agentrykit import config as C
from agentrykit import dispatch as D
from agentrykit import doctor as DR
from agentrykit import launch as L

LONG = "/tmp/" + "x" * 110
FAKE_TMUX = """#!/bin/sh
case "$1" in
  -V) echo "tmux 3.4" ;;
  *) echo "File name too long" >&2; exit 1 ;;
esac
"""


def cfg(**over):
    d = C.default_tree()
    d["project"]["name"] = "acme-app"
    d["claude"]["config_dir"] = "/acc/one"   # a launch needs a login to get as far as tmux
    return B.normalise(B._merge(d, over))


class SocketPathTest(unittest.TestCase):
    def test_limits_by_platform(self):
        self.assertIsNone(L.socket_problem({"TMUX_TMPDIR": "/tmp"}))
        msg = L.socket_problem({"TMUX_TMPDIR": LONG}, platform="linux")
        self.assertIn("over the 107-byte limit", msg)
        self.assertIn("TMUX_TMPDIR", msg)
        # a path that fits Linux but not macOS
        base = len(L.socket_path({"TMUX_TMPDIR": "/t"}))          # uid-dependent; aim for 105 bytes in all
        mid = {"TMUX_TMPDIR": "/t" + "y" * (105 - base)}
        self.assertIsNone(L.socket_problem(mid, platform="linux"))
        self.assertIn("103-byte", L.socket_problem(mid, platform="darwin"))

    def test_default_dir_is_tmp(self):
        self.assertTrue(L.socket_path({}).startswith("/tmp/tmux-"))


class FailingTmuxTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        self.root = t / "repo"
        self.root.mkdir()
        self.state = t / "state"
        bindir = t / "bin"
        bindir.mkdir()
        fake = bindir / "tmux"
        fake.write_text(FAKE_TMUX)
        fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
        self.env = mock.patch.dict(os.environ, {"PATH": f"{bindir}:{os.environ['PATH']}", "TMUX_TMPDIR": LONG,
                                                "AGENTRYKIT_STATE_DIR": str(self.state)})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_doctor_flags_a_too_long_path(self):
        d = DR.Doctor(self.root, None)
        d.check_tools()
        row = {c.name: c for c in d.checks}["tmux socket"]
        self.assertEqual(row.status, "fail")
        self.assertIn("bytes", row.detail)
        self.assertIn("TMUX_TMPDIR", row.fix)

    def test_doctor_ok_with_a_short_path(self):
        with mock.patch.dict(os.environ, {"TMUX_TMPDIR": "/tmp"}):
            d = DR.Doctor(self.root, None)
            d.check_tools()
        self.assertEqual({c.name: c for c in d.checks}["tmux socket"].status, "ok")

    def test_tmux_error_names_the_fix(self):
        with self.assertRaises(L.LaunchError) as cm:
            L.tmux("new-session", "-d")
        self.assertIn("File name too long", str(cm.exception))
        self.assertIn("shorter TMUX_TMPDIR", str(cm.exception))

    def test_failed_launch_marks_ticket_and_status_shows_it_then_blocks(self):
        c = cfg(roles={"reviewer": {"gated": False}}, limits={"max_restarts": 2})
        board = B.Board(self.state)
        t = board.add("reviewer", "Review the thing")
        act = D.Action("start", t["id"], "reviewer", name="acme-app Reviewer · T-1", model="opus", effort="medium")
        # first failure: back in the queue with the error on the ticket, and status shows it
        self.assertEqual(D.execute(self.root, c, self.state, [act], log=lambda s: None), 0)
        got = board.get(t["id"])
        self.assertEqual(got["status"], "triaged")
        self.assertIn("launch failed: tmux new-session: File name too long", got["notes"][-1]["text"])
        text = K.status(self.root, c)
        self.assertIn("WARNING: tmux socket path is", text)
        self.assertIn("launch failed (queued", text)
        self.assertIn(f"{t['id']} launch failed: tmux new-session", text)
        # second failure in a row reaches max_restarts: blocked for the lead, still showing the error
        D.execute(self.root, c, self.state, [act], log=lambda s: None)
        got = board.get(t["id"])
        self.assertEqual(got["status"], "blocked")
        self.assertIn("2 times in a row", got["notes"][-1]["text"])
        text = K.status(self.root, c)
        self.assertIn("blocked (needs you or the assistant)", text)
        self.assertIn("launch failed: tmux new-session", text.split("blocked (needs you or the assistant)")[1])
        # the lead requeues with a decision: the old failure no longer shows
        board.requeue(t["id"], "fixed TMUX_TMPDIR")
        self.assertNotIn("launch failed (queued", K.status(self.root, c))


if __name__ == "__main__":
    unittest.main()
