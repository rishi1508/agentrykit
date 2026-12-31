"""Home and the top chats never block: stall detection, report to Home, cancel, after sleep."""
import datetime as _dt
import json
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_registry import Base  # noqa: E402

import unittest  # noqa: E402

from agentrykit import stallguard as SG  # noqa: E402

ASK = """
 ☐ Approach

Which approach should I take?

❯ 1. Option A
     the quick one
  2. Option B
  3. Type something.

Enter to select · ↑/↓ to navigate · Esc to cancel
"""
PERMISSION = """
 Bash command
   rm -rf build
 Do you want to proceed?
 ❯ 1. Yes
   2. No
"""
# as `capture-pane -e` shows it: drawn between two rules, with styles, the footer in small letters
STYLED = ("\n  Still working on the pages.\n\n\x1b[38;5;153m" + "─" * 60 + "\n \x1b[1mBash command \x1b[0m\x1b[38;5;248m· "
          "\x1b[39mfrom the general-purpose agent\n\x1b[38;5;239m" + "╌" * 60 + "\n \x1b[2m\x1b[39m│ \x1b[0mrm -f $S/old.txt\n"
          "\x1b[38;5;239m" + "╌" * 60 + "\n\n \x1b[2m\x1b[39m│ \x1b[0mDangerous rm operation on a variable path\n\n"
          " Do you want to proceed?\n \x1b[38;5;153m❯ \x1b[38;5;248m1. \x1b[38;5;153mYes\x1b[39m\n"
          "\x1b[38;5;153m   \x1b[38;5;248m2. \x1b[39mNo\n\n \x1b[38;5;248mtab to amend · esc to cancel\x1b[39m\n"
          "\x1b[38;5;244m" + "─" * 60 + "\x1b[39m\n")
IDLE = "\n" + "─" * 40 + "\n> \n" + "─" * 40 + "\n"
DRAFT = "\n" + "─" * 40 + "\n> half a thought\n" + "─" * 40 + "\n"

T0 = 1_800_000_000.0
HOME = {"id": "home", "name": "Home", "pane": "%1", "key": "_main", "role": "main", "project": ""}
PROJ = {"id": "acme", "name": "acme (Assistant)", "pane": "%7", "key": "acme", "role": "assistant", "project": "acme"}


class Fakes:
    def __init__(self, screen=ASK, quiet=True, waiting=(0, "")):
        self.screen, self.quiet, self.wait = screen, quiet, waiting
        self.esc, self.told, self.announced = [], [], []

    def kw(self, state):
        return dict(capture=lambda p: self.screen, owner_quiet=lambda p, s: self.quiet,
                    waiting=lambda k, r: self.wait, escape=self.esc.append,
                    tell=lambda c, t: (self.told.append((c["id"], t)), "typed")[1],
                    announce=lambda c, t: self.announced.append((c["id"], t)),
                    aged=lambda t0, t1: t1 - t0, state=state, realert_s=0)


class OwnClose(unittest.TestCase):
    def test_the_kits_own_exit_dialog_is_not_reported(self):
        f, st = Fakes(PERMISSION), {}
        self.assertEqual(SG.check([], T0, rows=[{**PROJ, "closing": True}], **f.kw(st)), [])
        self.assertEqual((f.announced, f.esc, st), ([], [], {}))
        SG.check([], T0 + 60, rows=[{**PROJ, "closing": False}], **f.kw(st))
        self.assertEqual(len(f.announced), 1, "still open when the kit is not closing it: said")


class Question(unittest.TestCase):
    def test_finds_ask_and_permission_not_idle(self):
        self.assertIn("Which approach", SG.question(ASK))
        self.assertIn("proceed", SG.question(PERMISSION))
        self.assertIsNone(SG.question(IDLE))

    def test_a_styled_permission_question_is_no_draft(self):
        from agentrykit import watcher as W
        self.assertIn("Do you want to proceed?", SG.question(STYLED))
        self.assertIsNone(W.read_screen(STYLED)["draft"])
        self.assertFalse(W.own_choice(STYLED))
        self.assertTrue(W.own_choice(ASK))
        with mock.patch.object(W, "_capture", return_value=STYLED), \
                mock.patch.object(W.subprocess, "run", return_value=mock.Mock(returncode=0, stdout="0 %7")):
            self.assertEqual(W._look("%7", False)[0], W.QUESTION_OPEN)

    def test_a_quoted_question_above_a_live_input_line_is_none(self):
        self.assertIsNone(SG.question(PERMISSION + IDLE.replace(">", "❯")))
        self.assertIsNone(SG.question(PERMISSION + DRAFT))


class Cancel(unittest.TestCase):
    def run_at(self, f, st, t, rows=(PROJ,)):
        return SG.check([], t, rows=list(rows), **f.kw(st))

    def test_reported_at_once_cancelled_only_after_ten_minutes(self):
        f, st = Fakes(waiting=(3, "")), {}
        self.run_at(f, st, T0)
        self.run_at(f, st, T0 + SG.STALL_SEC - 1)
        self.assertEqual((f.esc, f.told), ([], []))
        self.assertEqual(len(f.announced), 1)                 # once per question
        self.assertIn("acme (Assistant) has a question open", f.announced[0][1])
        self.assertIn("Which approach should I take?", f.announced[0][1])
        self.assertIn("3 message(s) wait behind it", f.announced[0][1])

    def test_no_key_is_ever_pressed_on_a_permission_question(self):
        for screen in (PERMISSION, STYLED):
            for row in (PROJ, HOME):
                f, st = Fakes(screen=screen), {}
                for i in range(20):
                    self.run_at(f, st, T0 + i * SG.STALL_SEC, rows=(row,))
                self.assertEqual((f.esc, f.told), ([], []))
        f, st = Fakes(screen=STYLED), {}
        self.run_at(f, st, T0)
        self.assertIn("Do you want to proceed?", f.announced[0][1])
        self.assertIn("presses no key", f.announced[0][1])

    def test_an_open_question_is_said_again_every_two_hours(self):
        f, st = Fakes(screen=PERMISSION), {}
        kw = dict(f.kw(st), realert_s=7200)
        for t in (0, 30, 7199, 7200, 7230):
            SG.check([], T0 + t, rows=[PROJ], **kw)
        self.assertEqual(len(f.announced), 2)
        self.assertIn("still has a question open, for 120 min", f.announced[1][1])

    def test_cancel_announced_first_then_esc_then_note(self):
        f, st = Fakes(), {}
        order = []
        self.run_at(f, st, T0)
        kw = f.kw(st)
        kw["announce"] = lambda c, t: order.append("announce")
        kw["escape"] = lambda p: order.append("esc")
        kw["tell"] = lambda c, t: (order.append(("tell", t)), "typed")[1]
        did = SG.check([], T0 + SG.STALL_SEC, rows=[PROJ], **kw)
        self.assertEqual(order, ["announce", "esc", ("tell", SG.TIMEOUT_NOTE)])
        self.assertTrue(any("pressed Esc" in x for x in did))
        # same question still there: Esc again only after ESC_AGAIN_SEC, ESC_MAX in all
        SG.check([], T0 + SG.STALL_SEC + 30, rows=[PROJ], **kw)
        self.assertEqual(order.count("esc"), 1)
        for i in range(1, 6):
            SG.check([], T0 + SG.STALL_SEC + i * SG.ESC_AGAIN_SEC, rows=[PROJ], **kw)
        self.assertEqual(order.count("esc"), SG.ESC_MAX)
        self.assertEqual(order.count("announce"), 1)
        self.assertEqual(sum(1 for x in order if isinstance(x, tuple)), 1)

    def test_owner_pressing_keys_means_no_cancel(self):
        f, st = Fakes(quiet=False), {}
        self.run_at(f, st, T0)
        self.run_at(f, st, T0 + 2 * SG.STALL_SEC)
        self.assertEqual((f.esc, f.announced), ([], []))

    def test_new_question_is_a_new_stall(self):
        f, st = Fakes(), {}
        self.run_at(f, st, T0)
        self.run_at(f, st, T0 + SG.STALL_SEC)
        f.screen = IDLE
        did = self.run_at(f, st, T0 + SG.STALL_SEC + 30)
        self.assertIn("acme (Assistant): the open question has passed", did)
        f.screen = ASK.replace("Which approach", "Which colour")
        self.run_at(f, st, T0 + SG.STALL_SEC + 60)
        self.run_at(f, st, T0 + 2 * SG.STALL_SEC + 60)
        self.assertEqual((len(f.announced), len(f.esc)), (4, 2))     # each: open, then cancelled

    def test_sleep_does_not_count(self):
        f, st = Fakes(), {}
        kw = f.kw(st)
        kw["aged"] = lambda t0, t1: (t1 - t0) - 3600          # an hour of it asleep
        SG.check([], T0, rows=[PROJ], **kw)
        SG.check([], T0 + 3600 + SG.STALL_SEC - 5, rows=[PROJ], **kw)
        self.assertEqual(f.esc, [])
        SG.check([], T0 + 3600 + SG.STALL_SEC, rows=[PROJ], **kw)
        self.assertEqual(f.esc, ["%7"])

    def test_home_cancel_is_not_typed_into_home_first(self):
        with mock.patch("agentrykit.home.say") as say:
            SG._announce(HOME, "x")
            say.assert_not_called()
            SG._announce(PROJ, "x")
            say.assert_called_once()


class Queue(unittest.TestCase):
    def at(self, t):
        return _dt.datetime.fromtimestamp(t).astimezone().isoformat(timespec="seconds")

    def test_untaken_queue_is_said_to_home_every_two_hours_without_its_text(self):
        """The first word comes from home_tick._stuck_alert after two minutes; a draft is never cancelled."""
        f, st = Fakes(screen=DRAFT, waiting=(2, self.at(T0))), {}
        kw = dict(f.kw(st), realert_s=7200)
        SG.check([], T0 + SG.STALL_SEC, rows=[PROJ], **kw)
        SG.check([], T0 + SG.STALL_SEC + 7199, rows=[PROJ], **kw)
        self.assertEqual(f.announced, [])
        SG.check([], T0 + SG.STALL_SEC + 7200, rows=[PROJ], **kw)
        SG.check([], T0 + SG.STALL_SEC + 7230, rows=[PROJ], **kw)
        self.assertEqual(len(f.announced), 1)
        self.assertIn("Still 2 message(s) for acme (Assistant)", f.announced[0][1])
        self.assertIn("unsent draft", f.announced[0][1])
        self.assertEqual(f.esc, [])
        SG.check([], T0 + 90000, rows=[PROJ], **dict(kw, realert_s=0))
        self.assertEqual(len(f.announced), 1)                  # 0: once

    def test_homes_own_queue_is_left_to_its_own_alarm(self):
        f, st = Fakes(screen=DRAFT, waiting=(3, self.at(T0))), {}
        SG.check([], T0 + 2 * SG.STALL_SEC, rows=[HOME], **f.kw(st))
        self.assertEqual(f.announced, [])


class Slack(Base):
    def test_nothing_here_writes_to_the_owners_slack(self):
        from agentrykit import projects as PJ
        box = PJ.home_dir() / "slack-outbox"
        box.mkdir(parents=True)
        for screen in (ASK, PERMISSION, STYLED, DRAFT):
            for row in (PROJ, HOME):
                f, st = Fakes(screen=screen, waiting=(1, "2026-01-01T00:00:00+00:00")), {}
                for i in range(5):
                    SG.check([], T0 + i * 7200, rows=[row], **dict(f.kw(st), realert_s=7200))
        self.assertEqual(list(box.iterdir()), [])


class AfterSleep(Base):
    def test_woke_once_per_nap_first_call_baseline(self):
        st = {}
        naps = [(T0 - 500, T0 - 100)]
        self.assertEqual(SG.woke(T0, naps=lambda now: naps, state=st), 0.0)      # baseline
        self.assertEqual(SG.woke(T0 + 30, naps=lambda now: naps, state=st), 0.0)
        naps.append((T0 + 40, T0 + 900))
        self.assertEqual(SG.woke(T0 + 900, naps=lambda now: naps, state=st), T0 + 900)
        self.assertEqual(SG.woke(T0 + 930, naps=lambda now: naps, state=st), 0.0)

    def test_redelivers_and_restarts_watchers(self):
        snaps = [{"key": "a", "name": "a", "root": "/r/a", "top_pane": "%3", "top_role": "assistant", "outbox": 2,
                  "watcher": True},
                 {"key": "b", "name": "b", "root": "/r/b", "top_pane": None, "workers": 0, "watcher": False},
                 {"key": "c", "name": "c", "root": "/r/c", "paused": True, "top_pane": "%4", "watcher": True}]
        calls = []
        did = SG.after_sleep(snaps, deliver_home=lambda: calls.append("home") or ["Home: typed 1"],
                             deliver=lambda k, r, p, root: calls.append(("deliver", k, r, p)) or 2,
                             stop=lambda r: calls.append(("stop", str(r))), start=lambda r: calls.append(("start", str(r))))
        self.assertEqual(calls, ["home", ("deliver", "a", "assistant", "%3"), ("stop", "/r/a"), ("start", "/r/a")])
        self.assertIn("a: typed 2 waiting message(s) after sleep", did)
        self.assertIn("a: restarted its watcher after sleep", did)

    def test_tick_runs_recovery_only_after_a_nap(self):
        with mock.patch.object(SG, "woke", side_effect=[0.0, T0]), \
                mock.patch.object(SG, "after_sleep", return_value=["woke"]) as aft, \
                mock.patch.object(SG, "check", return_value=[]):
            self.assertEqual(SG.tick([], T0), [])
            self.assertEqual(SG.tick([], T0 + 30), ["woke"])
            aft.assert_called_once()


if __name__ == "__main__":
    unittest.main()
