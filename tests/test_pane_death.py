"""A worker chat's pane vanished three times mid-ticket and nothing said who closed it. Now a worker pane
records how its chat ended (pane-died hook: exit status, signal, last screen lines) before tmux closes it, a kit
stop logs who asked for it, dispatch quotes the reason in its "its chat is gone" note, and an idle tab's cleanup
never closes a ticket's pane. The real-tmux cases run on the private server conftest gives every test."""
import json
import os
import shutil
import signal
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import cockpitbar as CB
from agentrykit import dispatch as DP
from agentrykit import launch as L
from test_after_reboot import Base


def _tmux(*a: str) -> str:
    return subprocess.run(["tmux", "-u", *a], capture_output=True, text=True).stdout.strip()


def _events(state: Path) -> list[dict]:
    f = state / "logs" / L.PANE_LOG
    return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []


@unittest.skipUnless(shutil.which("tmux"), "needs tmux")
class RealPaneDeath(unittest.TestCase):
    """The death is reproduced: a worker pane's process ends while the chat sits idle."""

    def setUp(self):
        self.state = Path(tempfile.mkdtemp(prefix="akpd-"))
        self.addCleanup(shutil.rmtree, self.state, True)
        _tmux("new-session", "-d", "-s", "akpd", "sleep 600")

    def worker(self, cmd: str, ticket: str = "T-70") -> tuple[str, int]:
        pane = _tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", "akpd:", cmd)
        for opt, v in ((L.OPT_TICKET, ticket), (L.OPT_ROLE, "developer"), (L.OPT_ACCOUNT, "/acct/3")):
            _tmux("set-option", "-p", "-t", pane, opt, v)
        L.watch_pane_end(pane, self.state)
        return pane, int(_tmux("display-message", "-p", "-t", pane, "#{pane_pid}"))

    def ended(self, cmd: str, kill: bool = False) -> tuple[str, dict]:
        """Start a worker pane, end it (SIGTERM when `kill`), and return it with its last pane event once its
        pane-died hook has closed it. tmux 3.4 sometimes marks a pane dead without reaping its process (no exit
        status, no signal): then no pane-died hook fires at all. That try is the race, not the kit: it is closed and
        redone, up to 3 times."""
        for _ in range(3):
            pane, pid = self.worker(cmd)
            if kill:
                time.sleep(0.3)     # a real chat dies minutes in, not in the millisecond tmux is still starting it
                os.kill(pid, signal.SIGTERM)
            end, unreaped = time.monotonic() + 60, None
            while time.monotonic() < end:
                rows = {r.split(" ")[0]: r for r in
                        _tmux("list-panes", "-s", "-t", "akpd", "-F",
                              "#{pane_id} #{pane_dead}#{pane_dead_status}#{pane_dead_signal}").splitlines()}
                if pane not in rows:
                    return pane, _events(self.state)[-1]
                if rows[pane] == f"{pane} 1":     # dead, and tmux has no status for it
                    unreaped = unreaped or time.monotonic()
                    if time.monotonic() - unreaped > 5:
                        _tmux("kill-pane", "-t", pane)
                        break
                time.sleep(0.1)
            else:
                self.fail(f"{pane} still open: {_tmux('list-panes', '-s', '-t', 'akpd', '-F', '#{pane_id} #{pane_dead}')}")
        self.fail("tmux never reaped the pane's process in 3 tries")

    def test_a_signalled_chat_leaves_its_ticket_role_and_signal(self):
        pane, ev = self.ended("sleep 600", kill=True)
        self.assertEqual((ev["kind"], ev["pane"], ev["ticket"], ev["role"], ev["signal"]),
                         ("pane_died", pane, "T-70", "developer", "15"))
        self.assertTrue(L.last_pane_end(self.state, pane, "T-70").startswith("its claude ended with signal 15 at "))

    def test_a_chat_that_exits_by_itself_leaves_its_status_and_last_words(self):
        pane, ev = self.ended("echo 'API Error: socket hang up'; sleep 0.5; exit 3")
        self.assertEqual((ev["status"], ev.get("signal")), ("3", None))
        self.assertIn("API Error: socket hang up", ev["tail"])
        self.assertIn("exit status 3", L.last_pane_end(self.state, pane, "T-70"))

    def test_a_dead_pane_waiting_for_its_hook_is_not_a_live_chat(self):
        pane = _tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", "akpd:", "true")
        _tmux("set-option", "-p", "-t", pane, "remain-on-exit", "on")     # no hook: it stays, dead
        _tmux("set-option", "-p", "-t", pane, L.OPT_TICKET, "T-9")
        time.sleep(0.5)
        with mock.patch.object(L, "session_name", return_value="akpd"), mock.patch.object(L, "has_session",
                                                                                           return_value=True):
            self.assertNotIn(pane, {r["pane"] for r in L.panes({})})


class KitStopsSayWho(unittest.TestCase):
    def test_retire_finish_logs_who_stopped_the_chat_before_the_signal(self):
        state = Path(tempfile.mkdtemp(prefix="akpd-"))
        self.addCleanup(shutil.rmtree, state, True)
        a = mock.Mock(finish="4242", delay=0, oneshot=True, why="retired from outside: plugin x")
        with mock.patch.dict(os.environ, {"AGENTRYKIT_STATE_DIR": str(state)}), \
                mock.patch.object(L, "_cmdline", return_value="claude --resume"), \
                mock.patch.object(L.os, "kill") as kill:
            L._cmd_retire(a)
        kill.assert_called_once_with(4242, 15)
        ev = _events(state)[-1]
        self.assertEqual((ev["kind"], ev["pid"], ev["by"], ev["why"]),
                         ("chat_stopped", "4242", "ak retire", "retired from outside: plugin x"))

    def test_an_idle_mark_never_closes_a_tickets_pane(self):
        calls = []

        def tmux(*a, **k):
            calls.append(a)
            if a[0] == "list-panes":
                return "\n".join(CB.SEP.join(r) for r in (["@3", "developer", "%9", "1", "T-70"],
                                                           ["@3", "developer", "%10", "1", ""]))
            return "%12\n" if a[0] == "split-window" else ""
        with mock.patch.object(L, "tmux", side_effect=tmux):
            CB.place_pane("agentrykit-x", "developer", "/r", ["claude"])
        self.assertNotIn(("kill-pane", "-t", "%9"), calls)
        self.assertIn(("kill-pane", "-t", "%10"), calls)


class DispatchSaysHow(Base):
    def requeue_note(self) -> str:
        DP.execute(self.root, self.cfg.tree(), self.state,
                   [DP.Action("requeue", self.tid, "developer", reason="its chat (dev-1) is gone")], log=lambda s: None)
        return self.board.get(self.tid)["notes"][-1]["text"]

    def test_the_gone_note_quotes_how_the_chat_ended(self):
        L.note_pane_end(self.state, "pane_died", pane="%7", ticket=self.tid, signal="1")
        L.note_pane_end(self.state, "pane_died", pane="%7", ticket="T-other", status="0")
        self.assertIn("(its claude ended with signal 1 at ", self.requeue_note())

    def test_a_pane_closed_without_an_exit_says_so(self):
        self.assertIn("no exit logged", self.requeue_note())


if __name__ == "__main__":
    unittest.main()
