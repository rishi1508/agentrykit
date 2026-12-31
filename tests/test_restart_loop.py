"""Dead chats count toward limits.max_restarts with a backoff and show as looping; the daily $ cap is
on by default; a login whose chats die at start rests and the usage-limit screen is detected; dispatch reads the paused flag itself;
equal projects take turns."""
import datetime as dt
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import board as B
from agentrykit import budget as BU
from agentrykit import capacity as CAP
from agentrykit import cockpit as K
from agentrykit import config as C
from agentrykit import dispatch as D

NOW = dt.datetime(2026, 1, 10, 12, 0, tzinfo=dt.timezone.utc)


def iso(minutes=0.0):
    return (NOW + dt.timedelta(minutes=minutes)).isoformat()


def cfg(**over):
    d = C.default_tree()
    d["project"]["name"] = "acme-app"
    d["claude"]["config_dir"] = "/acc/one"   # every chat needs a login
    return B.normalise(B._merge(d, over))


def ticket(n, role="developer", **kw):
    t = {"id": f"T-{n}", "role": role, "priority": "P1", "created": "2026-01-10T10:00:00+00:00", "status": "new",
         "owner": "", "title": f"t{n}", "notes": [], "claim": None}
    t.update(kw)
    return t


def died(at):
    return {"at": at, "by": "dispatch", "text": "requeued: its chat (dev) is gone; requeued by dispatch"}


def starts(acts):
    return [a.ticket for a in acts if a.act == "start"]


class StateCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "acme"
        self.root.mkdir()
        self.state = Path(self.tmp.name) / "state"
        os.environ["AGENTRYKIT_STATE_DIR"] = str(self.state)
        os.environ["XDG_STATE_HOME"] = str(Path(self.tmp.name) / "xdg")
        self.board = B.Board(self.state)

    def tearDown(self):
        os.environ.pop("AGENTRYKIT_STATE_DIR", None)
        os.environ.pop("XDG_STATE_HOME", None)
        self.tmp.cleanup()


class DeadChatLoopTest(StateCase):
    """30 dispatch cycles used to give 31 starts."""

    def cycle(self, c, tid, started):
        """One dispatch pass against a chat that dies as soon as it starts."""
        for a in D.decide(D.Inputs(self.board.queued(), [], [], c)):
            if a.act == "start":
                self.board.claim(a.ticket, a.name)
                with self.board.lock():
                    t = self.board.get(a.ticket)
                    t["claim"]["pane"] = "%9"
                    self.board._write(t)
                started.append(a.ticket)
        ip = [t for t in self.board.all() if t["status"] == "in-progress"]
        acts = D.decide(D.Inputs([], ip, [], c, live_panes=set()))
        D.execute(self.root, c, self.state, acts, log=lambda s: None)

    def test_thirty_cycles_start_at_most_max_restarts_chats_then_block(self):
        c = cfg(limits={"max_restarts": 3})
        tid = self.board.add("developer", "dies at start")["id"]
        started: list[str] = []
        with mock.patch.object(D, "RESTART_BACKOFF_SEC", 0):
            for _ in range(30):
                self.cycle(c, tid, started)
        self.assertEqual(len(started), 3)
        got = self.board.get(tid)
        self.assertEqual(got["status"], "blocked")
        self.assertIn("3 times in a row", got["notes"][-1]["text"])
        self.assertIn(f"ak board requeue {tid}", got["notes"][-1]["text"])

    def test_backoff_holds_the_next_start(self):
        c = cfg()
        t1 = ticket(1, notes=[died(iso(-0.5))])
        acts = D.decide(D.Inputs([t1], [], [], c, now=NOW))
        self.assertEqual(starts(acts), [])
        self.assertIn("backing off", acts[0].reason)
        # one death waits 60 s, two wait 120 s
        self.assertEqual(starts(D.decide(D.Inputs([ticket(1, notes=[died(iso(-1.1))])], [], [], c, now=NOW))), ["T-1"])
        twice = [died(iso(-5)), died(iso(-1.5))]
        self.assertEqual(starts(D.decide(D.Inputs([ticket(1, notes=twice)], [], [], c, now=NOW))), [])
        twice = [died(iso(-5)), died(iso(-2.1))]
        self.assertEqual(starts(D.decide(D.Inputs([ticket(1, notes=twice)], [], [], c, now=NOW))), ["T-1"])

    def test_worker_notes_do_not_reset_the_count_but_a_requeue_does(self):
        work = {"at": iso(-3), "by": "dev", "text": "did some work"}
        self.assertEqual(D.restarts(ticket(1, notes=[died(iso(-9)), work, died(iso(-2))]))[0], 2)
        human = {"at": iso(-3), "by": "lead", "text": "requeued: fixed the login"}
        self.assertEqual(D.restarts(ticket(1, notes=[died(iso(-9)), human, died(iso(-2))]))[0], 1)
        self.assertEqual(D.restarts(ticket(1, notes=[died(iso(-9)), human]))[0], 0)

    def test_status_and_doctor_show_looping(self):
        c = cfg()
        tid = self.board.add("developer", "dies at start")["id"]
        self.board.claim(tid, "dev", pane="%9")
        ip = [self.board.get(tid)]
        D.execute(self.root, c, self.state, D.decide(D.Inputs([], ip, [], c, live_panes=set())), log=lambda s: None)
        from agentrykit import doctor as DR

        def doctor_checks():
            d = DR.Doctor(self.root, C.Config(data=c, raw={}))
            d.check_restarts()
            return d

        # one death is a bad start, not a loop
        self.assertNotIn("looping", K.status(self.root, c))
        self.assertEqual(doctor_checks().checks, [])
        self.board.claim(tid, "dev", pane="%9")
        ip = [self.board.get(tid)]
        D.execute(self.root, c, self.state, D.decide(D.Inputs([], ip, [], c, live_panes=set())), log=lambda s: None)
        text = K.status(self.root, c)
        self.assertIn("looping", text)
        self.assertIn(f"{tid} its chat died 2 of 3", text)
        d = doctor_checks()
        self.assertEqual([(x.status, x.name) for x in d.checks], [("warn", "looping")])
        self.assertIn(tid, d.checks[0].detail)


class DefaultCapTest(unittest.TestCase):
    def test_cap_is_off_by_default_and_opt_in(self):
        # no cost cap unless the owner sets one
        self.assertEqual(C.field_for("budget.daily_usd_max").default, 0.0)
        self.assertEqual(BU.DEFAULT_DAILY_USD, 0.0)
        self.assertEqual(BU.daily_cap(cfg()), 0.0)
        self.assertEqual(BU.daily_cap({}), 0.0)
        self.assertEqual(len(starts(D.decide(D.Inputs([ticket(1)], [], [], cfg(), spend_usd=999, now=NOW)))), 1)
        acts = D.decide(D.Inputs([ticket(1)], [], [], cfg(budget={"daily_usd_max": 20}), spend_usd=21, now=NOW))
        self.assertEqual(starts(acts), [])
        self.assertIn("daily $ cap", acts[0].reason)

    def test_old_alert_key_still_wins_over_the_default(self):
        self.assertEqual(BU.daily_cap(cfg(budget={"daily_usd": 7})), 7.0)
        self.assertEqual(BU.daily_cap(cfg(budget={"daily_usd": 7, "daily_usd_max": 9})), 9.0)


class LoginHealthTest(StateCase):
    """A login whose chats die at start (signed out, say) is not tried again and again."""

    def test_a_resting_login_starts_nothing_until_its_rest_is_over(self):
        c = cfg(claude={"config_dir": "~/.dead"})
        acts = D.decide(D.Inputs([ticket(1)], [], [], c, now=NOW, resting={"~/.dead": iso(5)}))
        self.assertEqual(starts(acts), [])
        self.assertIn("resting", acts[0].reason)
        acts = D.decide(D.Inputs([ticket(1)], [], [], c, now=NOW, resting={"~/.dead": iso(-1)}))
        self.assertEqual(len(starts(acts)), 1)               # its rest is over: it gets one try again

    def test_a_chat_dead_at_start_rests_its_login_longer_each_time(self):
        c = cfg(claude={"config_dir": "~/.dead"})
        claim = {"at": iso(-1), "owner": "dev", "account": "~/.dead", "pane": "%3"}
        ip = [ticket(5, status="in-progress", owner="dev", claim=claim)]
        acts = D.decide(D.Inputs([], ip, [], c, now=NOW, live_panes=set()))
        self.assertEqual([(a.act, a.account) for a in acts], [("requeue", "~/.dead")])
        # a chat that worked for an hour before its pane went is not the login's fault
        old = [ticket(6, status="in-progress", owner="dev", claim={**claim, "at": iso(-60)})]
        self.assertEqual([a.account for a in D.decide(D.Inputs([], old, [], c, now=NOW, live_panes=set()))], [""])
        D.note_death(self.state, "~/.dead", NOW)
        first = B.parse_time(D.load_resting(self.state, NOW)["~/.dead"])
        D.note_death(self.state, "~/.dead", NOW)
        second = B.parse_time(D.load_resting(self.state, NOW)["~/.dead"])
        self.assertGreater(first, NOW)
        self.assertGreater(second, first)
        D.clear_deaths(self.state, ["~/.dead"])
        self.assertEqual(D.load_resting(self.state, NOW), {})

    def test_an_old_death_count_expires(self):
        """Three deaths last week must not make today's first death rest the login for the maximum."""
        for _ in range(4):
            D.note_death(self.state, "~/.a", NOW - dt.timedelta(days=3))
        D.note_death(self.state, "~/.a", NOW)
        until = B.parse_time(D.load_resting(self.state, NOW)["~/.a"])
        self.assertEqual(until - NOW, dt.timedelta(seconds=D.RESTART_BACKOFF_SEC))   # a first death, not a fifth

    def test_marking_limited_keeps_the_death_count(self):
        D.note_death(self.state, "~/.a", NOW)
        D.mark_limited(self.state, "~/.a", iso(60))
        self.assertIn("~/.a", D.load_resting(self.state, NOW))
        self.assertEqual(D.load_limited(self.state), {"~/.a": iso(60)})


SCREEN = """\
● Working on the ticket…

  Claude usage limit reached. Your limit will reset at 3pm (UTC).

  /upgrade to increase your usage limit.
"""


class LimitScreenTest(StateCase):
    """Claude Code's usage-limit screen in a chat's pane."""

    def test_screen_is_read_with_its_reset_time(self):
        self.assertEqual(D.limit_screen(SCREEN, NOW), NOW.replace(hour=15).isoformat())
        self.assertEqual(D.limit_screen("You've hit your limit · resets 11:30am", NOW),
                         (NOW + dt.timedelta(days=1)).replace(hour=11, minute=30).isoformat())
        self.assertEqual(D.limit_screen("Weekly limit reached ∙ resets Jan 14, 9am", NOW),
                         NOW.replace(day=14, hour=9).isoformat())
        # no time on the screen: an hour, then it is tried again
        self.assertEqual(D.limit_screen("5-hour limit reached", NOW), (NOW + dt.timedelta(hours=1)).isoformat())

    def test_ordinary_output_is_not_a_limit_screen(self):
        self.assertIsNone(D.limit_screen("ran 12 tests, all passed\n> ", NOW))
        self.assertIsNone(D.limit_screen("", NOW))
        # only the bottom of the pane counts: the words scrolled far up are a chat talking about limits
        self.assertIsNone(D.limit_screen(SCREEN + "\n".join(f"line {i}" for i in range(40)), NOW))

    def test_decide_marks_the_login_and_starts_nothing(self):
        c = cfg(claude={"config_dir": "~/.a"})
        run = [D.Running("T-5", "developer", "~/.a", "%3")]
        acts = D.decide(D.Inputs([ticket(1)], [], run, c, now=NOW, limit_screens={"%3": iso(180)}))
        self.assertEqual([(a.act, a.ticket, a.account, a.pane) for a in acts if a.act == "limited"],
                         [("limited", "T-5", "~/.a", "%3")])
        self.assertEqual(starts(acts), [])

    def test_single_login_limited_starts_nothing(self):
        acts = D.decide(D.Inputs([ticket(1)], [], [], cfg(), now=NOW, limited={"/acc/one": iso(60)}))
        self.assertEqual(starts(acts), [])
        self.assertIn("limited", acts[0].reason)

    def test_execute_marks_requeues_and_gather_reads_the_pane(self):
        c = cfg(claude={"config_dir": "~/.a"})
        tid = self.board.add("developer", "x")["id"]
        self.board.claim(tid, "dev", account="~/.a", pane="%3")
        act = D.Action("limited", tid, "developer", "~/.a", reason=iso(180), pane="%3")
        retired = []
        with mock.patch("agentrykit.launch.retire_pane", lambda cfg, pane, reason, grace=0: retired.append(pane)):
            D.execute(self.root, c, self.state, [act], log=lambda s: None)
        self.assertEqual(D.load_limited(self.state), {"~/.a": iso(180)})
        got = self.board.get(tid)
        self.assertEqual(got["status"], "triaged")
        self.assertIn("usage limit", got["notes"][-1]["text"])
        self.assertEqual(D.restarts(got)[0], 0)          # a limit is not a dead start
        self.assertEqual(retired, ["%3"])
        workers = [{"pane": "%3", "ticket": tid}, {"pane": "pid:12", "ticket": "T-2"}, {"pane": "%4", "ticket": "T-3"}]
        seen = D.limit_screens(workers, NOW, capture=lambda p: SCREEN if p == "%3" else "busy")
        self.assertEqual(seen, {"%3": NOW.replace(hour=15).isoformat()})

    def test_a_chat_that_goes_on_by_itself_after_the_reset_is_left_alone(self):
        """Claude Code waits in the open chat and continues; closing it would throw its work away."""
        for line in ("Continuing automatically at 3:10am · esc to cancel", "Continuing shortly · esc to cancel"):
            screen = f"Usage limit reached · limit resets 3:10am\n{line}\n❯ \n"
            self.assertIsNotNone(D.limit_screen(screen, NOW))
            self.assertEqual(D.limit_screens([{"pane": "%3", "ticket": "T-1"}], NOW, capture=lambda p: screen), {})
        # the wait was cancelled: nobody continues it, so the kit does
        off = "Usage limit reached · limit resets 3:10am\nAutomatic continue cancelled. Your session will wait for you\n"
        self.assertIn("%3", D.limit_screens([{"pane": "%3", "ticket": "T-1"}], NOW, capture=lambda p: off))


class PausedTest(StateCase):
    """Without the ticker, `ak dispatch --dry-run` on a paused project said "start T-1"."""

    def register(self):
        from agentrykit import registry as R
        from agentrykit import util
        (self.root / util.KIT_DIR).mkdir()
        util.config_path(self.root).write_text('[project]\nname = "acme-app"\n')
        p, _ = R.ensure(self.root)
        return R, p

    def test_decide_starts_nothing_when_paused(self):
        acts = D.decide(D.Inputs([ticket(1)], [], [], cfg(), now=NOW, paused=True))
        self.assertEqual(starts(acts), [])
        self.assertIn("paused", acts[0].reason)

    def test_gather_reads_the_flag_from_the_registry(self):
        R, p = self.register()
        c = cfg()
        self.board.add("developer", "x")
        with mock.patch("agentrykit.launch.panes", lambda cfg: []):
            self.assertFalse(D.gather(self.root, c, self.state).paused)
            R.set_paused(p.key, True)
            inp = D.gather(self.root, c, self.state)
        self.assertTrue(inp.paused)
        self.assertEqual(starts(D.decide(inp)), [])

    def test_allot_written_by_a_dead_ticker_does_not_block_dispatch(self):
        """A fresh-looking allot.json of 0 slots stopped dispatch for 5 minutes after the
        ticker had died. Without a running ticker the file is ignored and dispatch works the share out itself."""
        from agentrykit import util
        R, p = self.register()
        CAP.write_allot({util.project_id(self.root): 0}, None, dt.datetime.now().astimezone())
        c = cfg()
        self.board.add("developer", "a")
        with mock.patch("agentrykit.launch.panes", lambda cfg: []):
            inp = D.gather(self.root, c, self.state)
            self.assertNotEqual(inp.allot, 0)
            self.assertEqual(len(starts(D.decide(inp))), 1)
            with mock.patch("agentrykit.home_tick.running_pid", lambda: 4242):    # ticker alive: its word stands
                self.assertEqual(D.gather(self.root, c, self.state).allot, 0)

    def test_no_ticker_dispatch_keeps_the_machine_cap(self):
        R, p = self.register()
        R.set_home("max_chats", "1")
        c = cfg()
        self.board.add("developer", "a")
        self.board.add("developer", "b")
        with mock.patch("agentrykit.launch.panes", lambda cfg: []):
            inp = D.gather(self.root, c, self.state)        # no allot.json: the ticker is not running
        self.assertEqual(inp.allot, 1)
        self.assertEqual(len(starts(D.decide(inp))), 1)


class RotationTest(unittest.TestCase):
    """6 equal projects, 4 slots: the last two by key got 0 on every pass."""

    def test_equal_projects_take_turns(self):
        ps = [CAP.Demand(id=f"p{i}", queued=3) for i in range(6)]
        got = {p.id: 0 for p in ps}
        for k in range(12):
            slots = CAP.allot(ps, None, {"max_chats": 4}, NOW + dt.timedelta(minutes=k * CAP.ROTATE_MIN))
            self.assertEqual(sum(slots.values()), 4)
            for i, n in slots.items():
                got[i] += n
        self.assertEqual(set(got.values()), {8})            # 12 turns x 4 slots / 6 projects

    def test_same_turn_gives_the_same_answer(self):
        ps = [CAP.Demand(id=f"p{i}", queued=3) for i in range(6)]
        a = CAP.allot(ps, None, {"max_chats": 4}, NOW)
        b = CAP.allot(list(reversed(ps)), None, {"max_chats": 4}, NOW + dt.timedelta(seconds=30))
        self.assertEqual(a, b)


if __name__ == "__main__":
    unittest.main()
