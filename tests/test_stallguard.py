"""Home and the top chats never block: stall detection, cancel, one Slack alert per stall, after sleep."""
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
IDLE = "\n" + "─" * 40 + "\n> \n" + "─" * 40 + "\n"
DRAFT = "\n" + "─" * 40 + "\n> half a thought\n" + "─" * 40 + "\n"

T0 = 1_800_000_000.0
HOME = {"id": "home", "name": "Home", "pane": "%1", "key": "_main", "role": "main", "project": ""}
PROJ = {"id": "acme", "name": "acme (Assistant)", "pane": "%7", "key": "acme", "role": "assistant", "project": "acme"}


class Fakes:
    def __init__(self, screen=ASK, quiet=True, waiting=(0, "")):
        self.screen, self.quiet, self.wait = screen, quiet, waiting
        self.esc, self.told, self.announced, self.alerts = [], [], [], []

    def kw(self, state):
        return dict(capture=lambda p: self.screen, owner_quiet=lambda p, s: self.quiet,
                    waiting=lambda k, r: self.wait, escape=self.esc.append,
                    tell=lambda c, t: (self.told.append((c["id"], t)), "typed")[1],
                    announce=lambda c, t: self.announced.append((c["id"], t)),
                    alert=lambda t: (self.alerts.append(t), "")[1], aged=lambda t0, t1: t1 - t0, state=state,
                    listing=lambda k, r: "", realert_s=0)


class Question(unittest.TestCase):
    def test_finds_ask_and_permission_not_idle(self):
        self.assertIn("Which approach", SG.question(ASK))
        self.assertIn("proceed", SG.question(PERMISSION))
        self.assertIsNone(SG.question(IDLE))


class Cancel(unittest.TestCase):
    def run_at(self, f, st, t, rows=(PROJ,)):
        return SG.check([], t, rows=list(rows), **f.kw(st))

    def test_nothing_before_ten_minutes(self):
        f, st = Fakes(), {}
        self.run_at(f, st, T0)
        self.run_at(f, st, T0 + SG.STALL_SEC - 1)
        self.assertEqual((f.esc, f.alerts, f.told, f.announced), ([], [], [], []))

    def test_cancel_announced_first_then_esc_then_note_and_one_alert(self):
        f, st = Fakes(), {}
        order = []
        f.kw_ = f.kw
        self.run_at(f, st, T0)
        kw = f.kw(st)
        kw["announce"] = lambda c, t: order.append("announce")
        kw["escape"] = lambda p: order.append("esc")
        kw["tell"] = lambda c, t: (order.append(("tell", t)), "typed")[1]
        kw["alert"] = lambda t: (order.append("alert"), "")[1]
        did = SG.check([], T0 + SG.STALL_SEC, rows=[PROJ], **kw)
        self.assertEqual(order, ["alert", "announce", "esc", ("tell", SG.TIMEOUT_NOTE)])
        self.assertTrue(any("pressed Esc" in x for x in did))
        # same question still there: no new alert, Esc again only after ESC_AGAIN_SEC, ESC_MAX in all
        SG.check([], T0 + SG.STALL_SEC + 30, rows=[PROJ], **kw)
        self.assertEqual(order.count("esc"), 1)
        for i in range(1, 6):
            SG.check([], T0 + SG.STALL_SEC + i * SG.ESC_AGAIN_SEC, rows=[PROJ], **kw)
        self.assertEqual(order.count("esc"), SG.ESC_MAX)
        self.assertEqual(order.count("alert"), 1)
        self.assertEqual(sum(1 for x in order if isinstance(x, tuple)), 1)

    def test_owner_pressing_keys_means_no_cancel(self):
        f, st = Fakes(quiet=False), {}
        self.run_at(f, st, T0)
        self.run_at(f, st, T0 + 2 * SG.STALL_SEC)
        self.assertEqual((f.esc, f.alerts), ([], []))

    def test_new_question_is_a_new_stall(self):
        f, st = Fakes(), {}
        self.run_at(f, st, T0)
        self.run_at(f, st, T0 + SG.STALL_SEC)
        f.screen = IDLE
        did = self.run_at(f, st, T0 + SG.STALL_SEC + 30)
        self.assertIn("acme (Assistant): the open question has passed", did)
        f.screen = PERMISSION
        self.run_at(f, st, T0 + SG.STALL_SEC + 60)
        self.run_at(f, st, T0 + 2 * SG.STALL_SEC + 60)
        self.assertEqual((len(f.alerts), len(f.esc)), (2, 2))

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

    def test_untaken_queue_alerts_once_per_oldest_message(self):
        f, st = Fakes(screen=DRAFT, waiting=(2, self.at(T0))), {}
        SG.check([], T0 + SG.STALL_SEC - 5, rows=[PROJ], **f.kw(st))
        self.assertEqual(f.alerts, [])
        did = SG.check([], T0 + SG.STALL_SEC + 1, rows=[PROJ], **f.kw(st))
        self.assertEqual(len(f.alerts), 1)
        self.assertIn("2 message(s) for acme (Assistant)", f.alerts[0])
        self.assertIn("an unsent draft sits on its input line", f.alerts[0])
        self.assertTrue(any("Slack alert sent" in x for x in did))
        SG.check([], T0 + SG.STALL_SEC + 300, rows=[PROJ], **f.kw(st))
        self.assertEqual(len(f.alerts), 1)
        f.wait = (1, self.at(T0 + 100))                       # the first went in, the next one waits on
        SG.check([], T0 + SG.STALL_SEC + 400, rows=[PROJ], **f.kw(st))
        self.assertEqual(len(f.alerts), 2)
        self.assertEqual(f.esc, [])                           # a draft is the owner's: never cancelled

    def test_draft_held_project_queue_realerts_every_two_hours_listing_what_waits(self):
        """A project Assistant's line held by a draft is told again every 2 h, with the messages."""
        f, st = Fakes(screen=DRAFT, waiting=(1, self.at(T0))), {}
        kw = dict(f.kw(st), listing=lambda k, r: "19 Dec 18:39 [shop] drop these?", realert_s=7200)
        SG.check([], T0 + SG.STALL_SEC, rows=[PROJ], **kw)
        SG.check([], T0 + SG.STALL_SEC + 7199, rows=[PROJ], **kw)
        self.assertEqual(len(f.alerts), 1)
        did = SG.check([], T0 + SG.STALL_SEC + 7200, rows=[PROJ], **kw)
        self.assertEqual(len(f.alerts), 2)
        self.assertTrue(any(", again)" in x for x in did))
        for a in f.alerts:
            self.assertIn("[shop] drop these?", a)
            self.assertIn("unsent draft", a)
        self.assertIn("still 1 message(s)", f.alerts[1])
        self.assertEqual(f.esc, [])
        SG.check([], T0 + SG.STALL_SEC + 9000, rows=[PROJ], **dict(kw, realert_s=0))
        self.assertEqual(len(f.alerts), 2)                     # 0: once per stall

    def test_waiting_list_is_oldest_first_and_clipped(self):
        ms = [{"at": self.at(T0 + 60 * i), "by": f"b{i}", "text": "x" * 250} for i in (3, 1, 2, 0)]
        out = SG.waiting_list(ms, limit=600)
        self.assertEqual([x.split("[")[1].split("]")[0] for x in out.splitlines()[:2]], ["b0", "b1"])
        self.assertIn("+2 more in the queue", out)

    def test_homes_own_queue_is_left_to_its_own_alarm(self):
        f, st = Fakes(screen=DRAFT, waiting=(3, self.at(T0))), {}
        SG.check([], T0 + 2 * SG.STALL_SEC, rows=[HOME], **f.kw(st))
        self.assertEqual(f.alerts, [])

    def test_queue_behind_open_question_is_one_alert(self):
        f, st = Fakes(screen=ASK, waiting=(1, self.at(T0))), {}
        SG.check([], T0, rows=[PROJ], **f.kw(st))
        SG.check([], T0 + SG.STALL_SEC, rows=[PROJ], **f.kw(st))
        self.assertEqual(len(f.alerts), 1)
        self.assertIn("question open", f.alerts[0])


class Slack(Base):
    def test_no_outbox_says_so(self):
        self.assertIn("no slack-outbox", SG.slack("hi"))

    def test_one_owner_note_per_alert_in_the_slack_outbox(self):
        from agentrykit import projects as PJ
        box = PJ.home_dir() / "slack-outbox"
        box.mkdir(parents=True)
        self.assertEqual(SG.slack("hi there", now=T0), "")
        self.assertEqual(SG.slack("again", now=T0), "")       # same second: its own file, nothing overwritten
        notes = sorted(json.loads(f.read_text())["text"] for f in box.iterdir())
        self.assertEqual(notes, ["again", "hi there"])
        f = next(box.iterdir())
        self.assertEqual(json.loads(f.read_text())["kind"], "owner_note")
        self.assertEqual(f.stat().st_mode & 0o777, 0o600)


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
