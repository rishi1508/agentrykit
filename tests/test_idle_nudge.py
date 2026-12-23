"""The watcher types one nudge into an idle worker pane whose ticket has been silent for
watch.stalled_minutes, at most once per ticket per hour, and still alerts as before."""
import datetime as dt
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import watcher as W

RULE = "─" * 40
IDLE = f"● ran the tests\n{RULE}\n❯ \n{RULE}\n  ⏵⏵ bypass permissions on · 1 shell still running\n"
DRAFT = f"● ran the tests\n{RULE}\n❯ wait, also check\n{RULE}\n  ⏵⏵ bypass permissions on\n"
BUSY = f"✻ Running… (2m 10s)\n\n{RULE}\n❯ \n{RULE}\n  esc to interrupt\n"
CFG = {"watch": {"stalled_minutes": 30}}     # load_config's default; a bare {} falls back to 3 h
AT = dt.datetime(2026, 11, 27, 12, 0, tzinfo=dt.timezone.utc)


def ticket(mins_silent, status="in-progress", tid="T-9"):
    return {"id": tid, "status": status, "updated": W.iso(AT - dt.timedelta(minutes=mins_silent))}


class IdleNudge(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.root = Path(self.d.name)
        self.sent = []
        self.rows = [{"pane": "%3", "ticket": "T-9"}]
        self.env = mock.patch.dict(os.environ, {"AGENTRYKIT_STATE_DIR": str(self.root / "state")})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.d.cleanup()

    def run_at(self, at, tickets, screen=IDLE, cfg=None, answer="", rows=None):
        def send(pane, text):
            self.sent.append((pane, text))
            return answer
        return W.idle_nudge_once(self.root, cfg if cfg is not None else CFG, at=at, tickets=tickets,
                                 panes=self.rows if rows is None else rows, capture=lambda p: screen, send=send)

    def test_idle_pane_of_silent_ticket_gets_one_nudge_per_hour(self):
        self.assertEqual(self.run_at(AT, [ticket(31)]), ["T-9"])
        self.assertEqual(len(self.sent), 1)
        self.assertTrue(self.sent[0][1].startswith(W.NUDGE_TEXT + " ("))       # then "(<shown id>, HH:MM)"
        self.assertTrue(self.sent[0][1].endswith(f"-9, {AT.astimezone():%H:%M})"))
        self.assertEqual(W.NUDGE_TEXT, "check your background job output and continue; hand back if done")
        later = AT + dt.timedelta(minutes=30)
        self.assertEqual(self.run_at(later, [ticket(61)]), [])            # within the hour: no second nudge
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.run_at(AT + dt.timedelta(minutes=61), [ticket(92)]), ["T-9"])
        self.assertEqual(len(self.sent), 2)

    def test_not_silent_long_enough(self):
        self.assertEqual(self.run_at(AT, [ticket(20)]), [])
        self.assertEqual(self.run_at(AT, [ticket(20)], cfg={"watch": {"stalled_minutes": 15}}), ["T-9"])

    def test_only_in_progress(self):
        for s in ("review", "blocked", "parked", "done"):
            self.assertEqual(self.run_at(AT, [ticket(90, status=s)]), [])
        self.assertEqual(self.sent, [])

    def test_never_over_a_draft_or_a_running_turn_or_a_dialog(self):
        for screen in (DRAFT, BUSY, "Do you want to proceed?\n❯ 1. Yes\n  2. No\n", ""):
            self.assertEqual(self.run_at(AT, [ticket(45)], screen=screen), [])
        self.assertEqual(self.sent, [])

    def test_headless_or_missing_pane_is_skipped(self):
        self.assertEqual(self.run_at(AT, [ticket(45)], rows=[{"pane": "pid:42", "ticket": "T-9"}]), [])
        self.assertEqual(self.run_at(AT, [ticket(45)], rows=[{"pane": "%4", "ticket": "T-8"}]), [])
        self.assertEqual(self.sent, [])

    def test_a_refused_send_is_not_counted(self):
        self.assertEqual(self.run_at(AT, [ticket(45)], answer="the owner used this pane 3 s ago"), [])
        self.assertEqual(self.run_at(AT + dt.timedelta(minutes=1), [ticket(46)]), ["T-9"])
        self.assertEqual(len(self.sent), 2)

    def test_nothing_while_the_project_is_paused(self):
        """Hourly idle nudges were typed into two chats while their project was paused."""
        got = W.idle_nudge_once(self.root, CFG, at=AT, tickets=[ticket(90)], panes=self.rows,
                                capture=lambda p: IDLE, send=lambda p, t: self.sent.append(t) or "", paused=True)
        self.assertEqual((got, self.sent), ([], []))
        self.assertEqual(self.run_at(AT, [ticket(90)]), ["T-9"])     # not paused (unregistered): nudged

    def test_off_switch(self):
        self.assertEqual(self.run_at(AT, [ticket(90)], cfg={"watch": {"stalled_minutes": 30, "idle_nudge": False}}), [])
        self.assertEqual(self.sent, [])

    def test_silent_alert_still_goes(self):
        items = W.tick(self.root, CFG, {"board": {}}, at=AT, tickets=[ticket(45)], slots_st={}, mem_gb=None,
                       spend_usd=None, daily_line="")
        self.assertTrue(any("silent" in it[1] for it in items))

    def test_two_nudges_differ(self):
        # the same line every time became Claude Code's grey suggested prompt, which looked like an unsent nudge
        self.run_at(AT, [ticket(31)])
        self.run_at(AT + dt.timedelta(minutes=61), [ticket(92)])
        self.assertEqual(len(self.sent), 2)
        self.assertNotEqual(self.sent[0][1], self.sent[1][1])
        self.assertTrue(all(t.startswith(W.NUDGE_TEXT) for _, t in self.sent))

    def gate(self, label, waiting=False):
        e = {"pid": 1, "label": label}
        return {"gate": {"holders": [] if waiting else [e], "waiting": [e] if waiting else []}}

    def silent(self, at, mins, slots_st):
        items = W.tick(self.root, CFG, {"board": {}}, at=at, tickets=[ticket(mins)], slots_st=slots_st, mem_gb=None,
                       spend_usd=None, daily_line="")
        return [it[1] for it in items if "silent" in it[1]]

    def test_no_silent_alert_or_nudge_while_its_merge_holds_or_waits_for_the_gate(self):
        # a worker waiting on its own `ak merge` (or a train with it) is not silent
        for st in (self.gate("merge T-9"), self.gate("merge T-9", waiting=True), self.gate("train T-1 T-9", waiting=True)):
            self.assertEqual(self.silent(AT, 45, st), [])
            self.assertEqual(W.idle_nudge_once(self.root, CFG, at=AT, tickets=[ticket(45)], panes=self.rows,
                                               capture=lambda p: IDLE, send=lambda p, t: self.sent.append(t) or "",
                                               slots_st=st), [])
        self.assertEqual(self.sent, [])

    def test_another_tickets_merge_does_not_hide_the_silence(self):
        self.assertEqual(len(self.silent(AT, 45, self.gate("merge T-90"))), 1)
        self.assertEqual(len(self.silent(AT, 45, {})), 1)

    def test_silence_clock_restarts_when_the_merge_ends(self):
        self.assertEqual(self.silent(AT, 45, self.gate("merge T-9")), [])
        self.assertEqual(self.silent(AT + dt.timedelta(minutes=20), 65, {}), [])         # 20 min since the gate
        said = self.silent(AT + dt.timedelta(minutes=31), 76, {})
        self.assertEqual(len(said), 1)
        self.assertIn("-9 silent 31m", said[0])


class SendNudge(unittest.TestCase):
    def test_clears_box_then_types_with_l_then_enter(self):
        calls = []
        with mock.patch.object(W, "send_problem", return_value="") as sp, \
             mock.patch.object(W.subprocess, "run", side_effect=lambda a, **k: calls.append(a)), \
             mock.patch.object(W, "_type_line", return_value="") as tl:
            self.assertEqual(W._send_nudge("%3", W.NUDGE_TEXT, {}), "")
        self.assertTrue(sp.call_args.kwargs["closing"])                   # a running turn is not nudged
        self.assertEqual(calls, [["tmux", "-u", "send-keys", "-t", "%3", "C-u"]])
        tl.assert_called_once_with("%3", W.NUDGE_TEXT, cfg={})              # -l, check, then Enter on its own

    def test_typed_text_is_never_cleared(self):
        with mock.patch.object(W, "send_problem", return_value="an unsent draft is on its input line"), \
             mock.patch.object(W.subprocess, "run") as run, mock.patch.object(W, "_type_line") as tl:
            self.assertIn("draft", W._send_nudge("%3", W.NUDGE_TEXT, {}))
        run.assert_not_called()
        tl.assert_not_called()


if __name__ == "__main__":
    unittest.main()
