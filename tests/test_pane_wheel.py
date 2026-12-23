"""A mouse wheel over the board or the task box put that pane in tmux copy-mode, which froze its last frame
("[122/122]") until someone pressed q. Now the kit's live views mark their own pane (@ak_view) and the cockpit's
wheel keys send the wheel to such a pane as mouse keys (or drop it), never copy-mode; a view stuck in copy-mode is
let out by the board loop itself after 60 s without a key (in copy-mode tmux reads the copy-mode key table,
not root, so no root binding can reach it). Chats keep tmux's own wheel.

The real-tmux cases run on the private server conftest gives every test, with a client attached in a pty so the
wheel goes through tmux's own mouse parsing."""
import fcntl
import os
import pty
import shutil
import struct
import subprocess
import termios
import threading
import time
import unittest
from unittest import mock

import datetime as dt
import io
import tempfile
from pathlib import Path

from speed import assert_fast

from agentrykit import board as B
from agentrykit import boardpane as P
from agentrykit import cockpitbar as CB


def _tmux(*a: str) -> str:
    return subprocess.run(["tmux", "-u", *a], capture_output=True, text=True).stdout.strip()


@unittest.skipUnless(shutil.which("tmux"), "needs tmux")
class RealWheel(unittest.TestCase):
    S = "agentrykit-wheeltest"

    def setUp(self):
        _tmux("new-session", "-d", "-s", self.S, "-x", "80", "-y", "24", "sleep 600")
        _tmux("set-option", "-g", "mouse", "on")
        self.chat = _tmux("display-message", "-p", "-t", f"{self.S}:", "#{pane_id}")
        self.view = _tmux("split-window", "-h", "-d", "-l", "40", "-P", "-F", "#{pane_id}", "-t", self.chat,
                          "sleep 600")
        _tmux("set-option", "-p", "-t", self.view, "@ak_view", "1")
        CB.bind_keys()
        self.attach()

    def attach(self):
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
        env = {**os.environ, "TERM": "xterm-256color"}
        self.client = subprocess.Popen(["tmux", "-u", "attach", "-t", self.S], stdin=slave, stdout=slave,
                                       stderr=slave, env=env, start_new_session=True)
        os.close(slave)
        self.master = master
        self.addCleanup(self._detach)
        threading.Thread(target=self._drain, daemon=True).start()
        for _ in range(100):
            if _tmux("list-clients", "-t", self.S):
                return
            time.sleep(0.05)
        self.fail("no client attached")

    def _drain(self):
        try:
            while os.read(self.master, 65536):
                pass
        except OSError:
            pass

    def _detach(self):
        self.client.terminate()
        self.client.wait(5)
        os.close(self.master)

    def wheel(self, pane: str, up: bool = True, ticks: int = 1):
        left = int(_tmux("display-message", "-p", "-t", pane, "#{pane_left}"))
        x, y = left + 5, 5
        for _ in range(ticks):
            os.write(self.master, f"\x1b[<{64 if up else 65};{x};{y}M".encode())
            time.sleep(0.05)
        time.sleep(0.4)

    def in_mode(self, pane: str) -> str:
        return _tmux("display-message", "-p", "-t", pane, "#{pane_in_mode}")

    def test_the_wheel_over_a_view_pane_never_opens_copy_mode(self):
        self.wheel(self.view, ticks=3)
        self.assertEqual(self.in_mode(self.view), "0")
        self.wheel(self.view, up=False)
        self.assertEqual(self.in_mode(self.view), "0")

    def test_a_chat_pane_keeps_copy_mode_on_the_wheel(self):
        self.wheel(self.chat)
        self.assertEqual(self.in_mode(self.chat), "1")

    def test_a_view_that_takes_the_mouse_gets_the_wheel_as_mouse_keys(self):
        got = os.path.join(os.environ["TMUX_TMPDIR"], "wheel.bytes")
        pane = _tmux("split-window", "-v", "-d", "-P", "-F", "#{pane_id}", "-t", self.view,
                     f"printf '\\033[?1000h\\033[?1006h'; stty raw -echo; head -c 6 > {got}; sleep 600")
        _tmux("set-option", "-p", "-t", pane, "@ak_view", "1")
        for _ in range(50):
            if _tmux("display-message", "-p", "-t", pane, "#{mouse_any_flag}") == "1":
                break
            time.sleep(0.05)
        top = int(_tmux("display-message", "-p", "-t", pane, "#{pane_top}"))
        left = int(_tmux("display-message", "-p", "-t", pane, "#{pane_left}"))
        os.write(self.master, f"\x1b[<64;{left + 3};{top + 2}M".encode())
        for _ in range(50):
            if os.path.exists(got) and os.path.getsize(got) >= 6:
                break
            time.sleep(0.05)
        self.assertEqual(self.in_mode(pane), "0")
        with open(got, "rb") as f:
            self.assertTrue(f.read().startswith(b"\x1b[<64;"))

    def test_bind_keys_twice_keeps_one_level(self):
        CB.bind_keys()
        CB.bind_keys()
        for key in ("M-1", "C-z", "MouseDown3Pane", "WheelUpPane"):
            cur = CB.theirs(key) or ""
            self.assertEqual(cur.count(CB.IN_KIT), 1, (key, cur))
        self.assertNotIn(CB.IN_KIT, _tmux("show-options", "-gqv", CB._orig_opt("WheelUpPane")))


class Peel(unittest.TestCase):
    def test_a_nested_binding_unwraps_to_the_users_own(self):
        inner = '"if-shell -F \\"' + CB.IN_KIT + '\\" \\"select-window -t :1\\" \\"send-keys M-1\\""'
        cmd = f'if-shell -F "{CB.IN_KIT}" "select-window -t :1" {inner}'
        self.assertEqual(CB._peel(cmd), "send-keys M-1")
        self.assertEqual(CB._peel("display-message hi"), "display-message hi")
        self.assertIsNone(CB._peel(""))
        self.assertIsNone(CB._peel(f'if-shell -F "{CB.IN_KIT}" "select-pane -t ="'))


@unittest.skipUnless(shutil.which("tmux"), "needs tmux")
class RealGuard(unittest.TestCase):
    """(2) the board's own safety net: out of copy-mode after 60 s in it with nothing moved."""

    def setUp(self):
        _tmux("new-session", "-d", "-s", "akguard", "-x", "60", "-y", "10", "seq 200; sleep 600")
        self.pane = _tmux("display-message", "-p", "-t", "akguard:", "#{pane_id}")
        for _ in range(50):
            if int(_tmux("display-message", "-p", "-t", self.pane, "#{history_size}") or 0) > 100:
                break
            time.sleep(0.05)
        self.t = [1000.0]
        self.g = P.PaneGuard(self.pane, clock=lambda: self.t[0])

    def fmt(self, f: str) -> str:
        return _tmux("display-message", "-p", "-t", self.pane, f)

    def test_sixty_seconds_in_copy_mode_with_nothing_moved_lets_the_pane_out(self):
        _tmux("copy-mode", "-t", self.pane)
        self.assertFalse(self.g.tick(scrub=True))                      # entered: the count starts
        self.assertNotEqual(self.fmt("#{history_size}"), "0", "no scrub while someone reads back")
        self.t[0] += 59
        self.assertFalse(self.g.tick(scrub=False))
        self.assertEqual(self.fmt("#{pane_in_mode}"), "1")
        self.t[0] += 2
        self.assertTrue(self.g.tick(scrub=False))
        self.assertEqual(self.fmt("#{pane_in_mode}"), "0")

    def test_scrolling_in_copy_mode_starts_the_count_again(self):
        _tmux("copy-mode", "-t", self.pane)
        self.g.tick(scrub=False)
        self.t[0] += 50
        _tmux("send-keys", "-X", "-t", self.pane, "scroll-up")
        self.assertFalse(self.g.tick(scrub=False))
        self.t[0] += 50
        self.assertFalse(self.g.tick(scrub=False))
        self.assertEqual(self.fmt("#{pane_in_mode}"), "1")

    def test_a_frame_tick_outside_copy_mode_drops_the_scrollback_in_the_same_call(self):
        calls = []
        g = P.PaneGuard(self.pane, run=lambda a: (calls.append(a), P.PaneGuard._tmux(a))[1])
        self.assertFalse(g.tick(scrub=True))
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.fmt("#{history_size}"), "0")


class CachedBoard(unittest.TestCase):
    """A key or a wheel tick redraws from the board it has: no re-read, no tmux call per key."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.b = B.Board(Path(self.tmp.name))
        for i in range(12):
            self.b.add("developer", f"task {i}")
        self.reads = {"fetch": 0, "paused": 0, "extra": 0, "inbox": 0}
        env = mock.patch.dict(os.environ, {"AGENTRYKIT_ROOT": self.tmp.name})   # as the cockpit starts the pane
        env.start()
        self.addCleanup(env.stop)

    def count(self, name, value):
        def f():
            self.reads[name] += 1
            return value() if callable(value) else value
        return f

    def test_forty_keys_read_the_board_once_and_a_tick_reads_it_again(self):
        t = [0.0]
        view = P.View(self.count("fetch", lambda: P.ordered(self.b.all())), size=lambda: (42, 20),
                      now=lambda: dt.datetime(2026, 11, 23, 12, tzinfo=dt.timezone.utc),
                      paused=self.count("paused", False), extra=self.count("extra", ""),
                      inbox=self.count("inbox", []))
        keys = iter(["j", "k"] * 20 + ["TICK", "j", "q"])

        def read(_):
            k = next(keys)
            if k == "TICK":                     # `every` seconds pass with no key
                t[0] += 5
                return ""
            return k

        class Guard:
            ticks = 0

            def tick(self, scrub):
                Guard.ticks += 1

        class Tty(io.StringIO):
            def isatty(self):
                return True
        started = time.perf_counter()
        P.loop(view, 5, Tty(), read, guard=Guard(), clock=lambda: t[0])
        took = time.perf_counter() - started
        # one read in View(), one on the first frame, one after the 5 s tick; the 41 keys read nothing
        self.assertEqual(self.reads, {"fetch": 3, "paused": 3, "extra": 3, "inbox": 3})
        self.assertLessEqual(Guard.ticks, 1 + 41 + 1 + 1)      # at most one tmux call a frame
        assert_fast(self, took, 2.0, "41 keys and a tick")


class ClippedMenu(unittest.TestCase):
    """(3) a menu run in place keeps each line inside the pane, cut with … like a board row."""

    MENU = ("Import into this project\n  1  role briefs (agent .md files and briefs)\n  2  rules files\n"
            "  3  caps file (key=value)\n  Enter  back\n")

    def lines(self, text: str, width: int) -> list[str]:
        buf = io.StringIO()
        c = P.Clipped(buf, width)
        for chunk in (text[:17], text[17:50], text[50:]):         # writes split anywhere
            c.write(chunk)
        c.flush()
        return buf.getvalue().split("\n")

    def test_the_import_menu_at_42_columns_never_wraps(self):
        got = self.lines(self.MENU, 42)
        self.assertTrue(all(len(x) <= 42 for x in got), got)
        self.assertEqual(got[1], "  1  role briefs (agent .md files and bri…")
        self.assertEqual(got[2], "  2  rules files")
        self.assertEqual(got[0], "Import into this project")

    def test_a_line_exactly_the_width_is_kept_whole_and_colour_takes_no_column(self):
        got = self.lines("\x1b[1m" + "x" * 10 + "\x1b[0m\n" + "y" * 11 + "\n", 10)
        self.assertEqual(got[0], "\x1b[1m" + "x" * 10 + "\x1b[0m")
        self.assertEqual(got[1], "y" * 9 + "…")

    def test_a_prompt_at_the_end_shows_on_flush(self):
        buf = io.StringIO()
        c = P.Clipped(buf, 6)
        c.write("Pick: ")
        c.flush()
        self.assertEqual(buf.getvalue(), "Pick: ")

    def test_clipped_swaps_stdout_and_puts_it_back(self):
        import sys
        before = sys.stdout
        out = io.StringIO()
        with mock.patch.object(P.shutil, "get_terminal_size", return_value=os.terminal_size((42, 20))):
            with P.clipped(out) as o:
                print(self.MENU, end="", file=sys.stdout)
                o.write("x" * 60 + "\n")
        self.assertIs(sys.stdout, before)
