"""Delivery into a REAL Claude Code pane: the other delivery tests use captured screens.

Opt-in, never in the gate: runs only with AK_REAL_PANE=1 (it starts `claude`, and one check submits a message,
so it spends a few tokens). It starts its own tmux server on a private socket (so no real chat pane is ever in
reach), one throwaway session in it running claude at 55x23 under a long /rename title, and kills only that
session by its exact name. How to run it: CONTRIBUTING.md."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from agentrykit import watcher as W

ON = os.environ.get("AK_REAL_PANE") == "1"
TITLE = "agentrykit real pane delivery check T-87 long title"
CLAUDE = "claude --model haiku --permission-mode default"    # an exit stays on screen, for the failure message


def _message(nonce: str) -> str:
    """480 chars, unique start (a scrolled 55x23 box shows only its end)."""
    head = f"{nonce} This is a delivery test: reply with only the word OK and use no tools. "
    body = " ".join(f"filler{i:03d}" for i in range(60))
    return (head + body)[:480]


@unittest.skipUnless(ON, "real Claude Code pane: opt-in, set AK_REAL_PANE=1")
class RealPaneDelivery(unittest.TestCase):
    def setUp(self):
        if not shutil.which("tmux") or not shutil.which("claude"):
            self.skipTest("needs tmux and claude on PATH")
        self.dir = Path(tempfile.mkdtemp(prefix="akrp"))         # short: a tmux socket path has a length limit
        self.sock = str(self.dir / "s")
        self.name = f"ak-real-pane-{os.getpid()}"
        self.t = f"={self.name}:"                                  # exact session name, never a prefix match
        # every tmux call the kit makes (no -S of its own) goes to our private server, not the owner's
        self.env = {k: os.environ.get(k) for k in ("TMUX", "AGENTRYKIT_SEND_PAUSE", "AGENTRYKIT_SEND_CHECK",
                                                    "AGENTRYKIT_QUIET_GAP")}
        os.environ["TMUX"] = f"{self.sock},0,0"
        for k in ("AGENTRYKIT_SEND_PAUSE", "AGENTRYKIT_SEND_CHECK"):   # the real pauses (conftest sets 0)
            os.environ.pop(k, None)
        os.environ["AGENTRYKIT_QUIET_GAP"] = "1"
        (self.dir / "cwd").mkdir()
        self.addCleanup(self._teardown)
        r = subprocess.run(["tmux", "-S", self.sock, "new-session", "-d", "-s", self.name, "-x", "55", "-y", "23",
                            "-c", str(self.dir / "cwd"),
                            f"{CLAUDE}; echo claude exited $?; sleep 600"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self._ready()
        self._keys("-l", f"/rename {TITLE}")
        renamed = lambda s: f" {TITLE} " in W._SGR.sub("", s) and W.read_screen(s)["draft"] == ""  # noqa: E731
        for _ in range(5):                       # a fresh chat may swallow the first Enter (its command menu)
            time.sleep(1.5)
            if renamed(self._screen()):
                break
            self._keys("Enter")
        self._wait(renamed, "the renamed, empty box", secs=20)

    def _teardown(self):
        subprocess.run(["tmux", "-S", self.sock, "kill-session", "-t", f"={self.name}"], capture_output=True)
        for k, v in self.env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.dir, ignore_errors=True)

    def _keys(self, *keys: str) -> None:
        subprocess.run(["tmux", "-S", self.sock, "send-keys", "-t", self.t, *keys], check=True)

    def _screen(self, history: bool = False) -> str:
        """The screen with its colours, as the kit reads it (a dim placeholder is no draft); `history`: plain text
        of all lines, scrollback included."""
        return subprocess.run(["tmux", "-S", self.sock, "capture-pane", "-p", "-t", self.t,
                               *(["-S", "-"] if history else ["-e"])], capture_output=True, text=True).stdout

    def _plain(self) -> str:
        return W._SGR.sub("", self._screen())

    def _wait(self, ok, what: str, secs: float = 60, history: bool = False) -> str:
        end = time.monotonic() + secs
        while True:
            s = self._screen(history)
            if ok(s):
                return s
            if time.monotonic() > end:
                self.fail(f"no {what} within {secs:.0f} s; the pane shows:\n{self._plain()}")
            time.sleep(0.5)

    def _ready(self) -> None:
        """Past the start screens (a new folder asks to be trusted): an empty input line."""
        end = time.monotonic() + 90
        while time.monotonic() < end:
            s = self._screen()
            if re.search(r"❯ *(\d\. *)?Yes, I trust", W._SGR.sub("", s)):
                self._keys("Enter")                     # only once Yes is chosen: Enter on "No, exit" quits claude
            elif "trust this folder" in W._SGR.sub("", s):
                self._keys("Down")
            elif W.read_screen(s)["draft"] == "":
                return
            time.sleep(1)
        self.fail(f"claude did not reach an empty input line; the pane shows:\n{self._plain()}")

    def _sent(self, nonce: str) -> int:
        """How many times a message starting with `nonce` was submitted (a user turn starts with the prompt)."""
        return len(re.findall(rf"^❯ {re.escape(nonce)}\b", self._screen(history=True), re.M))

    def _clear_by_hand(self) -> None:
        """What the owner does: Ctrl-U until the line is empty (one press kills one wrapped row)."""
        for _ in range(40):
            if W.read_screen(self._screen())["draft"] == "":
                return
            self._keys("C-u")
            time.sleep(0.4)
        self.fail(f"the input line did not clear; the pane shows:\n{self._plain()}")

    def test_long_message_into_short_pane_is_sent_once(self):
        """480 chars outgrow the 55x23 box ("↑ N more" on the titled border): typed and submitted once."""
        nonce = f"AKRP1-{os.getpid()}"
        why = W.type_message(self.t, _message(nonce))
        self.assertEqual(why, "", why)
        self._wait(lambda s: self._sent(nonce) >= 1, "submitted message", history=True)
        self._wait(lambda s: "OK" in s and not W.read_screen(s)["busy"], "finished reply", secs=90)
        self.assertEqual(self._sent(nonce), 1)
        self.assertEqual(W.read_screen(self._screen())["draft"], "")

    def test_owner_draft_is_never_typed_over_or_sent(self):
        """An owner's draft on the line: nothing typed, nothing submitted, the draft as it was."""
        draft = "owner draft, do not send"
        self._keys("-l", draft)
        self._wait(lambda s: W.read_screen(s)["draft"] == draft, "owner draft on the line", secs=10)
        nonce = f"AKRP2-{os.getpid()}"
        for pending in (False, True):
            why = W.type_message(self.t, _message(nonce), pending=pending)
            self.assertTrue(why, "type_message said sent over an owner's draft")
            self.assertFalse(W.may_hold_ours(why), why)
        time.sleep(2)
        self.assertEqual(W.read_screen(self._screen())["draft"], draft)
        self.assertNotIn(nonce, self._screen(history=True))

    def test_pending_copy_cleared_by_hand_is_never_retyped(self):
        """Ours left on the line (queued pending), then the owner clears the line: every later try is
        "sent" (nothing to do) and the copy is never typed again."""
        nonce = f"AKRP3-{os.getpid()}"
        msg = _message(nonce)
        self._keys("-l", msg)                                   # ours on the line, its Enter not taken (LEFT)
        self._wait(lambda s: W._same(W.read_screen(s)["draft"], msg), "our text on the line", secs=10)
        self._clear_by_hand()
        for _ in range(3):                                      # the ticker retries a pending message
            self.assertEqual(W.type_message(self.t, msg, pending=True), "")
            time.sleep(1)
        time.sleep(2)
        self.assertEqual(W.read_screen(self._screen())["draft"], "")
        self.assertEqual(self._sent(nonce), 0)
        self.assertNotIn(nonce, self._plain())


if __name__ == "__main__":
    unittest.main()
