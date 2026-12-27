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
                      until_file=None, until_time=None, until_ticket=None, waits_for=None)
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

    def test_a_park_says_what_it_waits_for(self):
        for kw in ({"note": "un-park when the rig finishes"}, {}, {"waits_for": "Asha"}):
            with self.assertRaises(B.BoardError):
                self._set(status="parked", **kw)
        self.assertEqual(self.board.get(self.t)["status"], "new")
        out, _ = self._set(waits_for="Asha", note="which colour?")
        self.assertIn("[parked] until Asha answers", out)
        self.assertEqual(self.board.wake_parked(AT), [])
        self._set(status="parked", note="asked again")                 # it has its reason already

    def test_until_ticket_wakes_once_all_are_done(self):
        x, y = (self.board.add("developer", n)["id"] for n in "xy")
        for bad in ("T-99", self.t, "NOPE-3"):
            with self.assertRaises(B.BoardError):
                self._set(until_ticket=bad)
        self._set(until_ticket=f"{x}, {y}")
        self.board.update(x, status="done")
        self.assertEqual(self.board.wake_parked(AT), [])
        self.board.update(y, status="done")
        (_, why), = self.board.wake_parked(AT)
        self.assertTrue(why.endswith("-3 done"), why)
        t = self.board.get(self.t)
        self.assertEqual((t["status"], t["woke"]["why"]), ("triaged", why))

    def test_until_another_projects_ticket(self):
        other = B.Board(self.root / "other", key="ZED")
        z = other.add("developer", "z")["id"]
        with mock.patch("agentrykit.registry.load", return_value=[mock.Mock(missing=False, root=self.root / "zed")]), \
                mock.patch.object(B, "key_of", side_effect=lambda r=None: "ZED" if r else "T"), \
                mock.patch.object(B, "board_for", return_value=other):
            self._set(until_ticket="zed-1")
            self.assertEqual(self.board.wake_parked(AT), [])
            other.update(z, status="done")
            self.assertEqual(self.board.wake_parked(AT), [(self.t, "ZED-1 done")])

    def test_the_top_chat_gets_one_line(self):
        from agentrykit import watcher as W
        self._set(until_time=AT.isoformat())
        st = {}
        tick = lambda: [x[1] for x in W.tick(self.root, {}, st, at=AT, tickets=self.board.all(), slots_st={}, mem_gb=None)]  # noqa: E731
        tick()
        self.board.wake_parked(AT)
        said = [x for x in tick() if "no longer parked" in x]
        self.assertEqual(len(said), 1)
        self.assertIn("2026-12-16 10:00 passed → run the rig", said[0])
        self.assertEqual([x for x in tick() if "parked" in x], [])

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

    def test_a_requeue_that_parks_says_what_it_waits_for(self):
        self.board.claim(self.t, "w")
        no = dict(until_file=None, until_time=None, until_ticket=None, waits_for=None)
        with mock.patch.object(B, "_board", return_value=self.board), mock.patch.object(B, "stop_after_requeue"), \
                mock.patch.object(B, "owner_session", return_value=False), redirect_stdout(io.StringIO()):
            with self.assertRaises(B.BoardError):
                B._cmd_requeue(mock.Mock(id=self.t, note="parked (waiting on the rig)", wait_browser=False, **no))
            self.assertEqual(self.board.get(self.t)["status"], "in-progress")
            B._cmd_requeue(mock.Mock(id=self.t, note="the rig is busy", wait_browser=False, **{**no, "until_time": "+1h"}))
        t = self.board.get(self.t)
        self.assertEqual((t["status"], t["owner"], bool(t["wake"]["time"])), ("parked", "", True))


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
