"""The cockpit's Status tab (usage, who works, tickets) and the per-session status bar."""
from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import launch as L
from agentrykit import logins
from agentrykit import statustab as S

SCREEN = """
  Current session
  ███▌                                               7% used
  Resets 5:40am (Asia/Calcutta)

  Current week (all models)
  ██████████████                                     28% used
  Resets Nov 18, 9:30pm (Asia/Calcutta)
"""


class Parse(unittest.TestCase):
    def test_both_windows(self):
        self.assertEqual(S.parse_usage(SCREEN), {"five": 7, "five_reset": "5:40am", "week": 28,
                                                 "week_reset": "Nov 18, 9:30pm"})

    def test_nothing(self):
        self.assertIsNone(S.parse_usage("❯ /usage\n loading"))

    def test_reset_times_and_time_left(self):
        at = time.mktime((2026, 11, 17, 1, 20, 0, 0, 0, -1))
        self.assertEqual(S.reset_at("5:40am", at) - at, 4 * 3600 + 20 * 60)          # a time alone: the next one
        self.assertEqual(S.reset_at("1am", at) - at, 23 * 3600 + 40 * 60)            # already passed today: tomorrow
        self.assertEqual(S.reset_at("Nov 18, 9:30pm", at) - at, 44 * 3600 + 10 * 60)
        self.assertGreater(S.reset_at("Jan 2, 9am", at) - at, 40 * 86400)            # a past date is next year's
        self.assertIsNone(S.reset_at("Fri", at))

    def test_reset_with_zone_and_progress_suffix(self):
        # Claude 2.1's /usage: the reset carries its zone and the window's progress
        import datetime as dt
        at = dt.datetime(2026, 12, 15, 0, 44, 12, tzinfo=dt.timezone(dt.timedelta(hours=5, minutes=30))).timestamp()
        kol = dt.timezone(dt.timedelta(hours=5, minutes=30))
        self.assertEqual(S.reset_at("4:40am (Asia/Kolkata) · 3h 54m of 5h", at),
                         dt.datetime(2026, 12, 15, 4, 40, tzinfo=kol).timestamp())
        self.assertEqual(S.reset_at("Dec 21, 7:30am (Asia/Kolkata) · day 1 of 7", at),
                         dt.datetime(2026, 12, 21, 7, 30, tzinfo=kol).timestamp())
        self.assertEqual(S.reset_at("4:40am (Europe/London)", at),        # the named zone, not the machine's
                         dt.datetime(2026, 12, 15, 4, 40, tzinfo=dt.timezone.utc).timestamp())
        self.assertEqual(S.reset_at("4:40am (No/Such_Zone)", at), S.reset_at("4:40am", at))   # unknown zone: local
        self.assertEqual((S.time_left(4 * 3600 + 7 * 60), S.time_left(6 * 86400 + 6 * 3600 + 5), S.time_left(59)),
                         ("4h 7m", "6d 6h", "1m"))


class FakeTmux:
    def __init__(self, screens):
        self.screens, self.calls = list(screens), []

    def __call__(self, *a):
        self.calls.append(a)
        if a[0] == "capture-pane":
            return self.screens.pop(0) if len(self.screens) > 1 else self.screens[0]
        return ""


class Probe(unittest.TestCase):
    def run_probe(self, screens):
        t = FakeTmux(screens)
        clock = iter(range(0, 1000)).__next__
        return S.probe("/x/acc", Path("/tmp"), timeout=50, tmux=t, clock=clock, nap=lambda s: None,
                       trust=False), t

    def test_reads_and_closes_its_session(self):
        got, t = self.run_probe(["starting", "❯ ", SCREEN])
        self.assertEqual(got["week"], 28)
        self.assertEqual(t.calls[-1][0], "kill-session")
        self.assertIn("CLAUDE_CONFIG_DIR=/x/acc", t.calls[0])

    def test_trust_dialog_is_an_error_not_a_hang(self):
        got, t = self.run_probe(["Is this a project you trust?\n❯ No, exit\n  Yes, I trust this folder"])
        self.assertIn("trust", got["error"])
        self.assertFalse(any(c[0] == "send-keys" for c in t.calls))
        self.assertEqual(t.calls[-1][0], "kill-session")

    def test_timeout_is_an_error(self):
        got, _ = self.run_probe(["❯ ", "nothing here"])
        self.assertIn("showed no numbers within 50 s (last line: nothing here)", got["error"])

    def test_default_folder_runs_without_config_dir(self):
        argv = S._claude_argv(str(Path.home() / ".claude"))
        self.assertEqual(argv[:3], ["env", "-u", "CLAUDE_CONFIG_DIR"])
        self.assertFalse(any(a.startswith("CLAUDE_CONFIG_DIR=") for a in argv))


class CacheAndRefresh(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.path = Path(self.d.name) / "usage-cache.json"

    def tearDown(self):
        self.d.cleanup()

    def test_failed_read_keeps_last_numbers(self):
        S.store("a", {"five": 10, "week": 20}, self.path, now=100)
        S.store("a", {"error": "boom"}, self.path, now=200)
        row = S.read_cache(self.path)["a"]
        self.assertEqual((row["five"], row["at"], row["error"], row["tried"]), (10, 100, "boom", 200))
        text = "\n".join(S.usage_lines("a", "a", row, None, False, 100 + 20 * 60))
        self.assertIn("10% used  90% left", text)
        self.assertIn("✗ re-read failed: boom", text)
        self.assertIn("read 20 min ago (re-reading failed since)", text)

    def test_config_dirs_are_read_at_the_same_time(self):
        seen, lock = [], threading.Lock()

        def reader(acc, cwd):
            with lock:
                seen.append(acc)
            time.sleep(0.4)
            return {"five": 1, "week": 2} if acc != "bad" else {"error": "refused"}

        t0 = time.monotonic()
        r = S.Refresh(["a", "b", "c", "bad"], Path("/tmp"), reader=reader, path=self.path)
        self.assertTrue(r.running)
        r.wait(5)
        self.assertLess(time.monotonic() - t0, 1.2)     # four 0.4 s reads, in parallel
        self.assertFalse(r.running)
        self.assertEqual(r.done, 4)
        c = S.read_cache(self.path)
        self.assertEqual(c["a"]["five"], 1)
        self.assertEqual(c["bad"]["error"], "refused")

    def test_a_reader_that_raises_shows_on_its_row(self):
        def reader(acc, cwd):
            raise RuntimeError("kaput")
        r = S.Refresh(["a"], Path("/tmp"), reader=reader, path=self.path)
        r.wait(5)
        self.assertIn("kaput", S.read_cache(self.path)["a"]["error"])

    def test_a_store_that_raises_still_lands_the_read(self):
        # disk full (ENOSPC) in store() must not leave `running` stuck True: 'r' could never read again
        def full(*a, **k):
            raise OSError(28, "No space left on device")
        with mock.patch.object(S, "store", full):
            r = S.Refresh(["a", "b"], Path("/tmp"), reader=lambda a, c: {"five": 1}, path=self.path)
            r.wait(5)
        self.assertFalse(r.running)
        self.assertEqual(r.landed, {"a", "b"})
        self.assertIn("No space left", r.failed["a"])
        self.assertIsNotNone(r.ended)


class Page(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.addCleanup(self.d.cleanup)
        self.path = Path(self.d.name) / "usage-cache.json"

    def test_page_has_every_section_and_the_live_bar(self):
        now = time.time()
        later = time.strftime("%I%p", time.localtime(now + 3 * 3600)).lstrip("0").lower()    # never between the read and now
        S.store("/h/agents", {"five": 40, "five_reset": later, "week": 90, "week_reset": "Fri"}, self.path, now=now - 3600)
        slow = threading.Event()
        r = S.Refresh(["/h/agents"], Path("/tmp"), reader=lambda a, c: (slow.wait(5), {"five": 1})[1], path=self.path)
        rows = [{"dir": "/h/agents"}]
        projs = [("acme", Path(self.d.name), {"roles": {"assistant": {}, "developer": {}}})]
        tickets = [{"id": "T-1", "title": "pick a colour", "status": "blocked", "notes": [{"text": "red or blue?"}]},
                   {"id": "T-2", "title": "b", "status": "review"}, {"id": "T-3", "title": "c", "status": "triaged"},
                   {"id": "T-4", "title": "d", "status": "new", "owner": "x"},
                   {"id": "T-5", "title": "e", "status": "done", "done_at": time.strftime("%Y-%m-%dT%H:%M:%S")}]
        with mock.patch.object(logins, "_now", logins.OneLogin()), \
                mock.patch.object(S, "cache_path", return_value=self.path), \
                mock.patch.object(S, "chats", return_value=[("assistant", "/h/agents", "working")]), \
                mock.patch.object(S, "_tickets", return_value=tickets), \
                mock.patch.object(S, "release_line", return_value="newest tag: v1.2 (16 Nov)"), \
                mock.patch.object(S, "runner_line", return_value="self (your own runner)"), \
                mock.patch.object(S, "heads_up", return_value=["Free memory is low (3 GB)."]), \
                mock.patch.object(S, "gate_lines", return_value=["  gate 0/1 running, 0 waiting"]):
            lines, rest = S.page(projs, rows, r, None, colour=False, home=False, now=now, clock="Tue 17 Nov, 01:00")
            slow.set()
            r.wait(5)
            again, _ = S.page(projs, rows, r, rest, colour=False, home=False, now=now)   # fast mode reuses the rest
        text = "\n".join(lines)
        for want in ("ACME STATUS  Tue 17 Nov, 01:00", "HOW MUCH CLAUDE IS LEFT", "⟳ re-reading", "0/1 login",
                     "This 5 hours", "40% used  60% left", "resets in", "90% used  10% left", "reset time unknown",
                     "WHO IS WORKING", "working", "Not started: Developer", "NEEDS YOU", "T-1 pick a colour  red or blue?",
                     "TASKS  0 being worked on · 1 in review · 1 queued (+1 claimed, not started) · 1 done in the "
                     "last 24 h", "RELEASE", "newest tag: v1.2",
                     "GITHUB RUNNER  self", "MACHINE", "GATE QUEUE", "HEADS-UP", "Free memory is low"):
            self.assertIn(want, text)
        self.assertEqual(again[-len(rest):], rest)
        self.assertIn("✓ re-read 1 login in", "\n".join(again))


class Pieces(unittest.TestCase):
    def test_pane_state_reads_what_claude_code_shows(self):
        self.assertEqual(S.pane_state("x\n✻ Thinking… (12s · esc to interrupt)\n> "), "working")
        self.assertEqual(S.pane_state("  ◯ Explore files  1m 2s · 3k tokens\n  ◯ Plan it  12s · 1k tokens\n>"),
                         "working (2 helper agents)")
        self.assertEqual(S.pane_state("> \n  1 shell · ? for shortcuts"), "running 1 background job")
        self.assertEqual(S.pane_state("> \n  ? for shortcuts\n\n\n"), "waiting")

    def test_scroll_hint(self):
        lines = [str(i) for i in range(50)]
        v = S.scroll(lines, 0, 10, False)
        self.assertEqual((len(v), v[-1].strip()), (10, "↓ 41 more lines: ↓ / PgDn to scroll"))
        self.assertEqual(S.scroll(lines, 999, 10, False)[0], "41")
        self.assertEqual(S.scroll(lines[:5], 0, 10, False), lines[:5])


    def test_scroll_counts_wrapped_rows_so_the_top_stays_on_screen(self):
        lines = ["title"] + ["x" * 90] * 6 + ["end"]            # each long line is two rows in a 50-column pane
        v = S.scroll(lines, 0, 10, False, 50)
        rows = sum(max(1, -(-len(x) // 50)) for x in v)
        self.assertLessEqual(rows, 10)
        self.assertEqual(v[0], "title")
        self.assertEqual(v[-1].strip(), "↓ 3 more lines")       # the short hint under 56 columns
        last = S.scroll(lines, 999, 10, False, 50)
        self.assertEqual(last[-2], "end")
        self.assertEqual(last[-1].strip(), "↑ more above")
        self.assertEqual(S.scroll(lines[:3], 0, 10, False, 120), lines[:3])


class Chats(unittest.TestCase):
    def test_top_chat_and_workers_count_board_and_status_panes_do_not(self):
        rows = L.SEP.join(["%1", "", "", "/usr/bin/python3 -m agentrykit launch assistant --here --name x"]) + "\n" + \
            L.SEP.join(["%2", "", "", "/usr/bin/python3 -m agentrykit board list --watch 5"]) + "\n" + \
            L.SEP.join(["%3", "", "", "/usr/bin/python3 -m agentrykit statustab"]) + "\n" + \
            L.SEP.join(["%4", "developer", "/acc/1", "claude --agent developer"]) + "\n"

        def tmux(*a, **k):
            return rows if a[0] == "list-panes" else "esc to interrupt" if a[-1] == "%4" else "> "
        with mock.patch.object(logins, "_now", logins.OneLogin()), \
                mock.patch.object(L, "has_session", return_value=True), mock.patch.object(L, "tmux", side_effect=tmux):
            got = S.chats({"project": {"name": "acme"}, "claude": {"config_dir": "/acc/1"}})
        self.assertEqual(sorted((r, st) for r, _d, st in got), [("assistant", "waiting"), ("developer", "working")])
        self.assertIn(("developer", "/acc/1", "working"), got)


class StatusBar(unittest.TestCase):
    def test_status_window_goes_after_the_first(self):
        calls = []

        def tmux(*a, **k):
            calls.append(a)
            return "assistant\ndeveloper-T-3\n" if a[0] == "list-windows" else ""
        with mock.patch.object(L, "tmux", side_effect=tmux):
            self.assertTrue(L.ensure_status_window("s", Path("/r"), [], home=True))
        nw = next(a for a in calls if a[0] == "new-window")
        self.assertEqual(nw[1:6], ("-d", "-a", "-t", "=s:^", "-n"))
        self.assertEqual(nw[-2:], ("statustab", "--home"))
        calls.clear()
        with mock.patch.object(L, "tmux", side_effect=lambda *a, **k: calls.append(a) or "assistant\nstatus\n"):
            self.assertFalse(L.ensure_status_window("s", Path("/r"), []))
        self.assertFalse(any(a[0] == "new-window" for a in calls))


if __name__ == "__main__":
    unittest.main()
