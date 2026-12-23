"""The cockpit menu's "Restart this chat" works while the chat runs (it is the only time anyone presses
it): the pane's own chat is stopped by its pid, the SAME pane resumes the SAME chat, from the project session and
from a tab linked into Home (whose session root is another folder), and every outcome is shown, never swallowed.
A private tmux server (TMUX_TMPDIR), a tmp project and a fake `claude` that records its chat like Claude Code."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_top_revive as TR  # noqa: E402

from agentrykit import cockpit as C  # noqa: E402
from agentrykit import cockpitbar as CB  # noqa: E402
from agentrykit import launch as L  # noqa: E402
from agentrykit import logins  # noqa: E402

# Like Claude Code: the open chat is recorded as $CLAUDE_CONFIG_DIR/sessions/<pid>.json {sessionId, pid}, and
# the process stays named claude (claude-sleep), so share.open_elsewhere sees it until it exits.
FAKE = """#!/bin/sh
echo "$@" >> "$AGENTRYKIT_STATE_DIR/argv.txt"
sid=""; prev=""
for a in "$@"; do
  case "$prev" in --resume|--session-id) sid="$a";; esac
  prev="$a"
done
mkdir -p "$CLAUDE_CONFIG_DIR/sessions"
printf '{"sessionId": "%s", "pid": %s}' "$sid" "$$" > "$CLAUDE_CONFIG_DIR/sessions/$$.json"
exec "$(dirname "$0")/claude-sleep" 120
"""


@unittest.skipUnless(shutil.which("tmux"), "needs tmux")
class RestartChatTmuxTest(unittest.TestCase):
    setUp, tearDown = TR.TopReviveTmuxTest.setUp, TR.TopReviveTmuxTest.tearDown
    chat, wait_for, wait_chat_started, layout, assert_in_place = (
        TR.TopReviveTmuxTest.chat, TR.TopReviveTmuxTest.wait_for, TR.TopReviveTmuxTest.wait_chat_started,
        TR.TopReviveTmuxTest.layout, TR.TopReviveTmuxTest.assert_in_place)
    fail = unittest.TestCase.fail

    def start(self):
        (self.bin / "claude").write_text(FAKE)
        (self.root / ".agentrykit" / "config.toml").write_text(
            f'[claude]\nconfig_dir = "{self.account()}"\n[lead]\nmode = "chat"\n[roles.assistant]\nkind = "solo"\n')
        C.up(self.root, self.c)
        return self.wait_for(lambda: (p := self.wait_chat_started()) and self.sessions() and p)

    def account(self):
        return Path(self.tmp.name) / "acc"

    def sessions(self):
        return sorted((self.account() / "sessions").glob("*.json"))

    def sid_of(self, pid):
        f = self.account() / "sessions" / f"{pid}.json"
        return json.loads(f.read_text())["sessionId"] if f.exists() else ""

    def runs(self):
        return [r for r in (self.state / "argv.txt").read_text().splitlines() if "--agent" in r]

    def restarted(self, first):
        return self.wait_for(lambda: (p := self.chat()) and p["pane_pid"] != first["pane_pid"]
                             and self.sid_of(p["pane_pid"]) and p, secs=20)

    def check_same_chat_same_pane(self, first, again, why="restarted from the cockpit menu"):
        self.assertEqual(again["pane_id"], first["pane_id"])                     # the same pane, in place
        self.assertEqual(self.sid_of(again["pane_pid"]), self.sid)               # the same chat id
        self.assertRegex(self.runs()[-1], f"--(resume|session-id) {self.sid}")   # (the fake writes no transcript)
        self.assertFalse(Path(f"/proc/{first['pane_pid']}").exists())           # the old chat is gone
        self.assertEqual(len([p for p in C._panes(self.sess) if C.is_top_chat(p, "assistant")]), 1)
        self.assertIn(why, self.runs()[-1])
        self.assertEqual(L.tmux("show-options", "-pqv", "-t", again["pane_id"], "remain-on-exit"), "")

    def test_restart_from_the_project_session_while_the_chat_runs(self):
        first = self.start()
        self.sid = self.sid_of(first["pane_pid"])
        said = []
        with mock.patch.object(CB, "_say", side_effect=lambda c, p, t: said.append(t)):
            rc = CB.pane_action(self.root, self.c, first["pane_id"], "restart", "-")
        self.assertEqual(rc, 0, said)
        self.assertIn("restarted in place", said[0])
        self.check_same_chat_same_pane(first, self.restarted(first))

    def test_restart_from_an_apex_linked_tab_uses_the_panes_project(self):
        first = self.start()
        self.sid = self.sid_of(first["pane_pid"])
        home = Path(self.tmp.name) / "home"
        home.mkdir()
        # Home: another session (root = the home folder) with the project's home tab linked in
        L.tmux("new-session", "-d", "-s", "apex-t", "-n", "main", "-c", str(home), "sleep", "300")
        L.tmux("set-option", "-t", "=apex-t:", CB.OPT_ROOT, str(home))
        L.tmux("link-window", "-d", "-s", first["window_id"], "-t", "=apex-t:")
        # the menu ran `cd <Home's root> && ak cockpit pane …` with the server's env, not the project's
        os.environ["AGENTRYKIT_ROOT"] = str(home)
        os.environ.pop("AGENTRYKIT_STATE_DIR", None)
        said = []
        with mock.patch.object(CB, "_say", side_effect=lambda c, p, t: said.append(t)):
            rc = C._bar_cmd(type("A", (), {"action": "pane", "args": [first["pane_id"], "restart", "-"]})())
        self.assertEqual(rc, 0, said)
        self.assertIn("restarted in place", said[0])
        again = self.restarted(first)
        self.check_same_chat_same_pane(first, again)
        self.assertIn(again["pane_id"], L.tmux("list-panes", "-s", "-t", "=apex-t", "-F", "#{pane_id}").split())

    def test_a_chat_open_outside_its_pane_is_refused_with_a_message(self):
        first = self.start()
        sid = self.sid_of(first["pane_pid"])
        # the same chat also open in a process that is not the pane's: never stop that one
        other = subprocess.Popen([str(self.bin / "claude-sleep"), "120"])
        try:
            (self.account() / "sessions" / f"{first['pane_pid']}.json").unlink()
            (self.account() / "sessions" / f"{other.pid}.json").write_text(
                json.dumps({"sessionId": sid, "pid": other.pid}))
            said = []
            with mock.patch.object(CB, "_say", side_effect=lambda c, p, t: said.append(t)):
                rc = CB.pane_action(self.root, self.c, first["pane_id"], "restart", "-")
            self.assertEqual(rc, 1)
            self.assertTrue(said and said[0].startswith("Restart failed:") and "outside its pane" in said[0], said)
            self.assertIsNone(other.poll())                                      # left alone
            self.assertEqual(self.chat()["pane_pid"], first["pane_pid"])         # nothing restarted
        finally:
            other.kill()
            other.wait()


class HelpersConfirmTest(unittest.TestCase):
    def test_running_helpers_ask_first_then_force_restarts(self):
        calls = []

        def tm(*a, **k):
            calls.append(a)
            if a[0] == "capture-pane":
                return "  ⏵⏵ accept edits on · ← 2 agents · esc to interrupt\n"
            return ""
        with mock.patch.object(CB, "tmux", side_effect=tm), mock.patch.object(CB, "pane_root", return_value="/p"), \
                mock.patch.object(CB, "_pane_env", return_value={}), \
                mock.patch.dict(os.environ, {"AGENTRYKIT_ROOT": "/p"}), \
                mock.patch.object(logins.get(), "restart_pane", return_value="ok") as rp:
            self.assertEqual(CB.restart_chat("/p", "%3", "cl"), 0)
            rp.assert_not_called()
            ask = next(a for a in calls if a[0] == "confirm-before")
            self.assertEqual(ask[1:4], ("-t", "cl", "-p"))
            self.assertEqual(ask[4], "Restarting stops 2 running helpers; restart anyway? (y/n)")
            self.assertIn("cockpit pane %3 restart cl force", ask[5])
            with mock.patch("agentrykit.board.kit_config", return_value={}), \
                    mock.patch("agentrykit.board.kit_state_dir", return_value=Path("/s")):
                self.assertEqual(CB.restart_chat("/p", "%3", "cl", force=True), 0)
            rp.assert_called_once()
        self.assertEqual(calls[-1], ("display-message", "-c", "cl", "-d", "6000", "ok"))

    def test_helper_count_reads_the_footer(self):
        for text, n in (("← 1 agent", 1), ("<- 3 agents", 3), ("no helpers here", 0)):
            with mock.patch.object(CB, "tmux", return_value=text):
                self.assertEqual(CB.running_helpers("%1"), n)

    def test_menu_passes_the_client(self):
        items = CB.menu_items("s", {"id": "%1", "role": "assistant"}, [], "assistant", {"assistant"}, "cl", "/p")
        i = items.index("  Restart this chat (keeps its history)")
        self.assertIn("cockpit pane %1 restart cl", items[i + 2])


if __name__ == "__main__":
    unittest.main()
