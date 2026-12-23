"""A park can carry a machine-checkable wake condition; dispatch requeues it once met."""
import datetime as _dt
import io
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from agentrykit import board as B

AT = _dt.datetime(2026, 12, 16, 10, 0, tzinfo=_dt.timezone(_dt.timedelta(hours=5, minutes=30)))


class ParkWakeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.board = B.Board(self.root / "state")
        self.t = self.board.add("developer", "run the rig")["id"]

    def tearDown(self):
        self.tmp.cleanup()

    def _set(self, **kw):
        a = mock.Mock(id=self.t, status=None, note=None, checkpoint=None, title=None, scope=None, details=None,
                      priority=None, model=None, owner=None, role=None, ask_owner=False,
                      until_file=None, until_time=None)
        for k, v in kw.items():
            setattr(a, k, v)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(B, "_board", return_value=self.board), mock.patch.object(B, "chat_check"), \
                mock.patch.object(B, "owner_session", return_value=False), redirect_stdout(out), redirect_stderr(err):
            B._cmd_set(a)
        return out.getvalue(), err.getvalue()

    def test_until_file_parks_and_wakes_when_the_file_appears(self):
        done = self.root / "rig.done"
        out, err = self._set(until_file=str(done))
        self.assertIn("[parked] until", out)
        self.assertEqual(err, "")
        self.assertEqual(self.board.wake_parked(AT), [])
        self.assertEqual(self.board.get(self.t)["status"], "parked")
        done.write_text("")
        self.assertEqual(self.board.wake_parked(AT), [(self.t, f"{done} exists")])
        t = self.board.get(self.t)
        self.assertEqual(t["status"], "triaged")
        self.assertNotIn("wake", t)
        self.assertIn(self.t, [q["id"] for q in self.board.queued()])

    def test_until_time_wakes_once_passed(self):
        self._set(status="parked", until_time=AT.isoformat())
        self.assertEqual(self.board.wake_parked(AT - _dt.timedelta(minutes=1)), [])
        self.assertEqual(len(self.board.wake_parked(AT)), 1)

    def test_free_text_park_warns(self):
        _, err = self._set(status="parked", note="un-park when the rig finishes")
        self.assertIn("nothing wakes a free-text park", err)

    def test_leaving_the_park_drops_the_condition(self):
        self._set(until_file=str(self.root / "x"))
        self._set(status="triaged")
        self.assertNotIn("wake", self.board.get(self.t))

    def test_until_with_another_status_is_refused(self):
        with self.assertRaises(B.BoardError):
            self._set(status="blocked", until_time="+1h")

    def test_parse_until_time(self):
        self.assertEqual(B.parse_until_time("+90m", AT), (AT + _dt.timedelta(minutes=90)).isoformat())
        self.assertEqual(B.parse_until_time("09:00", AT), (AT + _dt.timedelta(hours=23)).isoformat())
        self.assertEqual(B.parse_until_time("11:30", AT), (AT + _dt.timedelta(hours=1, minutes=30)).isoformat())
        with self.assertRaises(B.BoardError):
            B.parse_until_time("when the rig ends", AT)

    def test_requeue_park_note_warns(self):
        self.board.claim(self.t, "w")
        err = io.StringIO()
        with mock.patch.object(B, "_board", return_value=self.board), mock.patch.object(B, "stop_after_requeue"), \
                mock.patch.object(B, "owner_session", return_value=False), redirect_stdout(io.StringIO()), \
                redirect_stderr(err):
            B._cmd_requeue(mock.Mock(id=self.t, note="parked (waiting on the rig)", wait_browser=False))
        self.assertIn("nothing wakes a free-text park", err.getvalue())


if __name__ == "__main__":
    unittest.main()


class DispatchWakesTest(unittest.TestCase):
    def _run(self, dry_run):
        from agentrykit import dispatch as D
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        state = Path(tmp.name) / "state"
        board = B.Board(state)
        tid = board.add("developer", "x")["id"]
        board.update(tid, status="parked", wake={"time": AT.isoformat()})
        lock = mock.MagicMock()
        lock.return_value.__enter__.return_value = True
        a = mock.Mock(mark_limited=None, signin=None, clear_limited=None, dry_run=dry_run, json=True, role=None)
        with mock.patch.object(B, "project_root", return_value=Path(tmp.name)), \
                mock.patch.object(B, "kit_state_dir", return_value=state), \
                mock.patch.object(B, "kit_config", return_value={}), mock.patch.object(D, "dispatch_lock", lock), \
                mock.patch.object(D, "gather"), mock.patch.object(D, "decide", return_value=[]), \
                mock.patch.object(D, "execute"), redirect_stdout(io.StringIO()):
            D._cmd(a)
        return board.get(tid)["status"]

    def test_dispatch_wakes_a_due_park(self):
        self.assertEqual(self._run(dry_run=False), "triaged")

    def test_dry_run_changes_nothing(self):
        self.assertEqual(self._run(dry_run=True), "parked")
