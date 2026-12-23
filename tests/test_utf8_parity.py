"""Symbols under a non-UTF-8 locale (LANG=en_IN showed every icon as "_"), the session's own name in the
terminal tab, and the fixes ported from the earlier cockpit (send pause, stale board, wheel, stuck prompts...)."""
import datetime as dt
import io
import re
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import boardpane as BP
from agentrykit import dispatch as D
from agentrykit import launch as L
from agentrykit import selfupdate as SU
from agentrykit import term
from agentrykit import watcher as W

PKG = Path(L.__file__).resolve().parent


class Locale(unittest.TestCase):
    def test_utf8_test_is_tmux_own(self):
        self.assertFalse(L.locale_is_utf8({"LANG": "en_IN"}))
        self.assertFalse(L.locale_is_utf8({}))
        self.assertTrue(L.locale_is_utf8({"LANG": "en_IN.UTF-8"}))
        self.assertTrue(L.locale_is_utf8({"LC_CTYPE": "C.utf8", "LANG": "en_IN"}))
        self.assertFalse(L.locale_is_utf8({"LC_ALL": "C", "LANG": "en_US.UTF-8"}))   # the first one set decides

    def test_pane_gets_a_utf8_ctype(self):
        self.assertEqual(L.utf8_env({"LANG": "en_IN"}, "linux"), {"LC_CTYPE": "C.UTF-8"})
        self.assertEqual(L.utf8_env({"LC_ALL": "en_IN", "LANG": "en_IN"}, "linux"), {"LC_ALL": "C.UTF-8"})
        self.assertEqual(L.utf8_env({"LANG": "en_IN"}, "darwin"), {"LC_CTYPE": "en_US.UTF-8"})
        self.assertEqual(L.utf8_env({"LANG": "en_GB.UTF-8"}), {})

    def test_window_env_carries_it(self):
        with mock.patch.dict("os.environ", {"LANG": "en_IN", "LC_ALL": "", "LC_CTYPE": ""}), \
                mock.patch.object(L.sys, "platform", "linux"), \
                mock.patch.object(L, "ensure_shim", return_value=Path("/tmp/shim")):
            args = L.window_env(Path("/tmp/p"), Path("/tmp/s"))
        self.assertIn("LC_CTYPE=C.UTF-8", args)

    def test_attach_asks_for_utf8(self):
        self.assertEqual(L.attach_argv("=s")[:3], ["tmux", "-u", "attach"])

    def test_every_tmux_call_has_u(self):
        """A tmux client started without -u under LANG=en_IN prints every non-ASCII character as "_"."""
        bad = []
        for f in PKG.rglob("*.py"):
            for n, line in enumerate(f.read_text().splitlines(), 1):
                for m in re.finditer(r'(?:\[|_sh\()"tmux", "([^"]+)"', line):
                    if m.group(1) not in ("-u", "-V"):
                        bad.append(f"{f.name}:{n}")
        self.assertEqual(bad, [])


class Tmux(unittest.TestCase):
    def test_empty_target_is_refused(self):
        with mock.patch("shutil.which", return_value="/usr/bin/tmux"), mock.patch("subprocess.run") as run:
            with self.assertRaises(L.LaunchError):
                L.tmux("respawn-pane", "-k", "-t", "")
            self.assertEqual(L.tmux("kill-pane", "-t", "", check=False), "")
            run.assert_not_called()

    def test_session_has_its_own_name_and_look(self):
        calls = []
        with mock.patch.object(L, "tmux", side_effect=lambda *a, **k: calls.append(a) or "0"):
            L.own_session("agentrykit-acme-1234", "acme #1")
        opts = {a[3]: a[4] for a in calls if a[:2] == ("set-option", "-t")}
        self.assertTrue(all(a[2] == "=agentrykit-acme-1234:" for a in calls if a[:2] == ("set-option", "-t")))
        self.assertEqual(opts["set-titles-string"], "acme ##1 · #W")
        self.assertIn(" ACME ##1 ☰ ", opts["status-left"])   # in capitals
        self.assertEqual(opts["mouse"], "on")
        self.assertEqual(opts["bell-action"], "none")
        self.assertNotIn(("set-option", "-s", "escape-time", "10"), calls)   # "0" is already short

    def test_slow_esc_and_no_extended_keys_are_raised(self):
        calls = []
        vals = {"escape-time": "500", "extended-keys": "off"}
        with mock.patch.object(L, "tmux", side_effect=lambda *a, **k: calls.append(a) or vals.get(a[-1], "")):
            L.own_session("s", "acme")
        self.assertIn(("set-option", "-s", "escape-time", "10"), calls)
        self.assertIn(("set-option", "-s", "extended-keys", "on"), calls)

    def test_project_label(self):
        self.assertEqual(L.project_label({"project": {"name": "acme-app", "root": "/x/y"}}), "acme-app")
        self.assertEqual(L.project_label({"project": {"root": "/x/shop"}}), "shop")


class Ascii(unittest.TestCase):
    def test_fallback(self):
        self.assertTrue(term.needs_ascii("ascii"))
        self.assertTrue(term.needs_ascii("latin-1"))
        self.assertFalse(term.needs_ascii("utf-8"))
        with mock.patch.dict("os.environ", {"AGENTRYKIT_ASCII": "1"}):
            self.assertTrue(term.needs_ascii("utf-8"))
        self.assertEqual(term.ascii_glyphs("acme · board ↓ 3 more… ✓"), "acme - board v 3 more... v")

    def test_stream(self):
        raw = io.BytesIO()
        inner = io.TextIOWrapper(raw, encoding="ascii")
        out = term.AsciiOut(inner)
        out.write("a › b · ☃\n")
        out.flush()
        self.assertEqual(raw.getvalue(), b"a > b - ?\n")


def _screen(draft: str) -> str:
    rule = "─" * 20
    return f"older output\n{rule}\n> {draft}\n{rule}\n  ? for shortcuts\n"


class SendLine(unittest.TestCase):
    def _run(self, screens):
        calls = []
        shots = iter(screens)

        def run(argv, **k):
            calls.append(argv)
            out = next(shots) if "capture-pane" in argv else ""
            return mock.Mock(returncode=0, stdout=out)
        with mock.patch("subprocess.run", side_effect=run):
            ok = W.send_line("%1", "hello there team", sleep=lambda s: None)
        return ok, len([a for a in calls if a[-1] == "Enter"])

    def test_enter_is_separate_and_rechecked(self):
        t = "hello there team"          # looks: the empty line, then after the paste it must show exactly our text
        self.assertEqual(self._run([_screen(""), _screen(t), _screen("")]), (True, 1))           # sent: one Enter
        self.assertEqual(self._run([_screen(""), _screen(t), _screen(t), _screen("")]), (True, 2))
        self.assertEqual(self._run([_screen("")] + [_screen(t)] * 5), (False, W.SEND_ENTERS))    # then LEFT
        self.assertEqual(self._run([_screen(t), _screen("")]), (True, 1))      # already there: Enter, no paste


class Board(unittest.TestCase):
    def test_failed_refresh_keeps_last_view(self):
        rows = [[{"id": "T-1", "title": "a", "status": "ready"}]]

        def fetch():
            if rows:
                return rows.pop()
            raise ValueError("half-written")
        v = BP.View(fetch, size=lambda: (60, 12))
        v.refresh()
        self.assertEqual([t["id"] for t in v.ts], ["T-1"])
        self.assertIn("stale", v.stale)
        self.assertIn("stale", v.lines()[-1])

    def test_wheel_scrolls(self):
        keys = BP.split_keys("\x1b[<64;5;5M\x1b[<65;5;5Mq\x1b[<0;5;5M\x1b[<0;5;5m")
        self.assertEqual(BP.wheel_keys(keys), ["\x1b[A"] * 3 + ["\x1b[B"] * 3 + ["q"])


class LimitScreen(unittest.TestCase):
    now = dt.datetime(2026, 11, 16, 12, 0)

    def test_last_result_counts(self):
        self.assertIsNotNone(D.limit_screen("⏺ did a thing\n  ⎿  You've hit your session limit · resets 3pm\n", self.now))

    def test_busy_or_quoted_is_not_limited(self):
        self.assertIsNone(D.limit_screen("⎿ You've hit your session limit\n✶ Working… esc to interrupt\n", self.now))
        self.assertIsNone(D.limit_screen("⎿ You've hit your session limit\n⏺ Back to the payments fix\n", self.now))


PROMPT = """⏺ Bash(rm -rf build)
╭──────────────────────────╮
│ Bash command             │
│ Do you want to proceed?  │
│ ❯ 1. Yes                 │
│   2. No                  │
╰──────────────────────────╯
"""


class StuckPrompts(unittest.TestCase):
    def test_pending_prompt(self):
        self.assertIn("Do you want to proceed?", W.pending_prompt(PROMPT))
        self.assertIsNone(W.pending_prompt("they asked: Do you want to proceed? and I said yes\n"))

    def test_pending_mcp_server_prompt(self):
        """The "New MCP server found" dialog has no numbered Yes; its live cursor and footer count."""
        screen = ("● earlier output\n" + "─" * 40 + "\n   New MCP server found in this project: firebase-crashlytics\n\n"
                  " MCP servers may execute code or access system resources.\n\n Use this MCP server\n\n"
                  " Use this and all future MCP servers in this project\n\n  ❯ Continue without using this MCP server\n\n"
                  "   Enter to confirm · Esc to cancel\n")
        q = W.pending_prompt(screen)
        self.assertIn("New MCP server found", q)
        self.assertIn("firebase-crashlytics", q)
        self.assertIn("Continue without", q)
        # the footer quoted higher up, with the chat's own input line below: not pending
        self.assertIsNone(W.pending_prompt(screen + "● done\nmore text\nand more\n> \n"))
        # a normal idle input box is not a prompt
        self.assertIsNone(W.pending_prompt("● hi\n" + "─" * 40 + "\n❯ \n" + "─" * 40 + "\n  ⏵⏵ bypass permissions on\n"))

    def test_lead_hears_once_after_ten_minutes(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d, mock.patch.object(W, "deliver") as deliver:
            root = Path(d)
            rows = [{"pane": "%3", "ticket": "T-9", "name": "acme Developer"}, {"pane": "pid:42", "ticket": "T-8"}]
            run = lambda t: W.stuck_prompts_once(root, {}, now=t, panes=rows, capture=lambda p: PROMPT)
            self.assertEqual(run(1000), [])
            self.assertEqual(len(run(1000 + 601)), 1)
            self.assertEqual(run(1000 + 1300), [])
            self.assertEqual(deliver.call_count, 1)
            self.assertIn("T-9", deliver.call_args[0][2])


class Respawn(unittest.TestCase):
    def test_only_view_panes_in_kit_sessions(self):
        sep = L.SEP
        rows = "\n".join([sep.join(["%1", "agentrykit-acme-1", "python3 -m agentrykit board list --watch 5"]),
                          sep.join(["%2", "agentrykit-acme-1", "python3 -m agentrykit launch dev --here"]),
                          sep.join(["%3", "agentrykit-home", "python3 -m agentrykit home panel usage --watch 5"]),
                          sep.join(["%4", "other", "python3 -m agentrykit board list --watch 5"])])
        with mock.patch.object(L, "tmux") as t:
            self.assertEqual(SU.respawn_views(rows), 2)
        self.assertEqual([c.args[3] for c in t.call_args_list], ["%1", "%3"])


if __name__ == "__main__":
    unittest.main()
