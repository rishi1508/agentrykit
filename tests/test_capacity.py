"""Capacity allotment: the pure split, allot.json freshness, the usage-source chain."""
import datetime as dt
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("AGENTRYKIT_TRUST", "all")   # the usage_command here is the test's own

from agentrykit import board as B  # noqa: E402
from agentrykit import capacity as CAP
from agentrykit import config as C
from agentrykit import dispatch as D

NOW = dt.datetime(2026, 1, 10, 12, 0, tzinfo=dt.timezone.utc)
HOME = {"max_chats": 6, "pace_target_pct": 85}


def d(i, prio="normal", queued=5, running=0, paused=False, own=6):
    return CAP.Demand(i, prio, queued, running, paused, own)


def win(used, hours_left=2.0, burn=0.0, name="5h"):
    return CAP.Window(name, used, (NOW + dt.timedelta(hours=hours_left)).isoformat(), burn)


def cfg(**over):
    t = C.default_tree()
    t["project"]["name"] = "acme-app"
    return B.normalise(B._merge(t, over))


class AllotTest(unittest.TestCase):
    def test_priorities_split_six_slots_3_2_1(self):
        ps = [d("a", "high"), d("b", "normal"), d("c", "low")]
        self.assertEqual(CAP.allot(ps, None, HOME, NOW), {"a": 3, "b": 2, "c": 1})

    def test_spill_over_when_high_wants_one(self):
        ps = [d("a", "high", queued=1), d("b", "normal"), d("c", "low")]
        out = CAP.allot(ps, None, HOME, NOW)
        self.assertEqual(out["a"], 1)
        self.assertEqual(sum(out.values()), 6)
        self.assertGreaterEqual(out["b"], out["c"])

    def test_share_never_above_want_or_own_max(self):
        ps = [d("a", "high", queued=9, own=2), d("b", "low", queued=1)]
        self.assertEqual(CAP.allot(ps, None, HOME, NOW), {"a": 2, "b": 1})

    def test_zero_when_a_window_is_at_target(self):
        u = CAP.Usage((win(85.0), win(10.0, name="7d")))
        self.assertEqual(CAP.machine_slots(u, HOME, NOW), 0)
        self.assertEqual(CAP.allot([d("a", "high")], u, HOME, NOW), {"a": 0})

    def test_projection_cut_at_70_with_fast_burn(self):
        u = CAP.Usage((win(70.0, hours_left=2, burn=15.0),))   # proj 100: floor(6 * 15 / 30) = 3
        self.assertEqual(CAP.machine_slots(u, HOME, NOW), 3)
        steep = CAP.Usage((win(70.0, hours_left=4, burn=50.0),))  # floor(6 * 15 / 200) = 0 -> at least 1
        self.assertEqual(CAP.machine_slots(steep, HOME, NOW), 1)
        near = CAP.Usage((win(82.0, hours_left=4, burn=50.0),))   # within 5 of target: may reach 0
        self.assertEqual(CAP.machine_slots(near, HOME, NOW), 0)

    def test_tightest_window_wins(self):
        u = CAP.Usage((win(70.0, burn=15.0), win(20.0, name="7d", hours_left=100, burn=1.3)))
        self.assertEqual(CAP.machine_slots(u, HOME, NOW), 3)

    def test_weekly_cap_off_leaves_only_the_5h_window(self):
        """The week may run out; only the 5 h window paces, the week stops at 98 %."""
        week = win(78.0, name="7d", hours_left=100, burn=1.0)          # projects to 178 %: cut hard today
        u = CAP.Usage((win(10.0, burn=1.0), week))
        self.assertLess(CAP.machine_slots(u, HOME, NOW), 6)
        off = {**HOME, "weekly_cap": 0}
        self.assertEqual(CAP.machine_slots(u, off, NOW), 6)
        self.assertEqual(CAP.machine_slots(CAP.Usage((win(70.0, hours_left=2, burn=15.0), week)), off, NOW), 3)
        self.assertEqual(CAP.machine_slots(CAP.Usage((win(10.0), win(90.0, name="7d"))), off, NOW), 6)
        stopped = CAP.Usage((win(10.0), win(98.0, name="7d")))
        self.assertEqual(CAP.machine_slots(stopped, off, NOW), 0)
        self.assertEqual(CAP.weekly_stopped(stopped, off).used_pct, 98.0)
        self.assertIsNone(CAP.weekly_stopped(stopped, HOME))
        self.assertEqual(CAP.machine_slots(stopped, {**off, "weekly_stop_pct": 100}, NOW), 6)
        live = CAP.Usage((win(34.0, name="five_hour", burn=1.0), win(80.0, name="week", hours_left=100, burn=1.0)))
        self.assertLess(CAP.machine_slots(live, HOME, NOW), 6)        # the names login_usage really writes
        self.assertEqual(CAP.machine_slots(live, off, NOW), 6)

    def test_slow_burn_keeps_full_cap(self):
        self.assertEqual(CAP.machine_slots(CAP.Usage((win(50.0, burn=1.0),)), HOME, NOW), 6)

    def test_unknown_usage_is_the_plain_cap(self):
        self.assertEqual(CAP.machine_slots(None, HOME, NOW), 6)
        self.assertEqual(CAP.machine_slots(None, {}, NOW), 16)       # the registry's [home] default (16)

    def test_paused_project_gets_zero(self):
        out = CAP.allot([d("a", "high", paused=True, running=2), d("b")], None, HOME, NOW)
        self.assertEqual(out, {"a": 0, "b": 4})     # a's two chats still run: the machine holds 6 in all

    def test_deterministic_tie_break_by_id(self):
        ps = [d("zeta"), d("alpha"), d("mid")]
        home = {"max_chats": 4}
        out = CAP.allot(ps, None, home, NOW)
        self.assertEqual(out, {"zeta": 1, "alpha": 2, "mid": 1})
        self.assertEqual(CAP.allot(list(reversed(ps)), None, home, NOW), out)

    def test_running_counts_and_below_running_kills_nobody(self):
        ps = [d("a", "high", queued=0, running=4), d("b", "low", queued=4)]
        out = CAP.allot(ps, None, {"max_chats": 3}, NOW)
        self.assertEqual(out, {"a": 2, "b": 0})     # a's 4 already fill the cap of 3: b starts nothing yet
        q = [{"id": "T-1", "role": "developer", "priority": "P1", "created": "2026-01-10T10:00:00+00:00",
              "status": "new", "owner": "", "title": "t", "notes": [], "claim": None}]
        acts = D.decide(D.Inputs(q, [], [D.Running(f"T-{i}", "developer") for i in range(10, 14)], cfg(), now=NOW,
                                 allot=out["a"]))
        self.assertEqual([(x.act, x.reason) for x in acts], [("skip", "max_chats 2 reached")])


class AllotFileTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old = os.environ.get("XDG_STATE_HOME")
        os.environ["XDG_STATE_HOME"] = self.tmp.name

    def tearDown(self):
        if self.old is None:
            os.environ.pop("XDG_STATE_HOME", None)
        else:
            os.environ["XDG_STATE_HOME"] = self.old
        self.tmp.cleanup()

    def test_fresh_stale_missing(self):
        p = CAP.write_allot({"acme-app-1": 2}, CAP.Usage((win(10.0),)), NOW)
        self.assertEqual(p, Path(self.tmp.name) / "agentrykit" / "_home" / "allot.json")
        self.assertEqual(json.loads(p.read_text())["usage"]["windows"][0]["name"], "5h")
        self.assertEqual(CAP.read_allot("acme-app-1", NOW + dt.timedelta(minutes=4)), 2)
        self.assertIsNone(CAP.read_allot("acme-app-1", NOW + dt.timedelta(minutes=6)))
        self.assertIsNone(CAP.read_allot("other", NOW))
        p.write_text("not json")
        self.assertIsNone(CAP.read_allot("acme-app-1", NOW))


class UsageChainTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.old = os.environ.get("AGENTRYKIT_NO_PLUGINS")
        os.environ["AGENTRYKIT_NO_PLUGINS"] = "1"

    def tearDown(self):
        if self.old is None:
            os.environ.pop("AGENTRYKIT_NO_PLUGINS", None)
        else:
            os.environ["AGENTRYKIT_NO_PLUGINS"] = self.old
        self.tmp.cleanup()

    def test_nothing_set_is_unknown(self):
        self.assertIsNone(CAP.usage(self.root, cfg(), NOW, scan=lambda *a: self.fail("no scan")))

    def test_usage_command(self):
        out = {"windows": [{"name": "5h", "used_pct": 42, "resets_at": "2026-01-10T14:00:00+00:00"}]}
        cmd = f"{sys.executable} -c 'print({json.dumps(json.dumps(out))})'"
        u = CAP.usage(self.root, cfg(capacity={"usage_command": cmd}), NOW)
        self.assertEqual((u.windows[0].used_pct, u.source), (42.0, "command"))

    def test_broken_command_falls_through_to_estimate(self):
        recs = [{"ts": (NOW - dt.timedelta(minutes=30)).isoformat(), "input": 100, "output": 900, "cache_w": 0},
                {"ts": (NOW - dt.timedelta(hours=3)).isoformat(), "input": 0, "output": 1000, "cache_w": 0},
                {"ts": (NOW - dt.timedelta(days=2)).isoformat(), "input": 0, "output": 5000, "cache_w": 0}]
        c = cfg(capacity={"usage_command": "false", "window_tokens": {"5h": 10000}})
        u = CAP.usage(self.root, c, NOW, scan=lambda dirs, since: recs)
        w = u.windows[0]
        self.assertEqual((u.source, w.name, w.used_pct, w.burn_pct_per_h), ("estimate", "5h", 20.0, 10.0))
        self.assertEqual(w.resets_at, (NOW + dt.timedelta(hours=2)).isoformat())

    def test_limited_login_reads_as_full(self):
        until = (NOW + dt.timedelta(hours=1)).isoformat()
        u = CAP.usage(self.root, cfg(), NOW, limited={"": until})
        self.assertEqual((u.windows[0].used_pct, u.source), (100.0, "limited"))
        self.assertEqual(CAP.machine_slots(u, HOME, NOW), 0)
        past = (NOW - dt.timedelta(hours=1)).isoformat()
        self.assertIsNone(CAP.usage(self.root, cfg(), NOW, limited={"": past}))

    def test_an_urgent_ticket_gets_a_chat_though_the_paced_budget_is_full(self):
        paced = CAP.Usage((CAP.Window("five_hour", 31.0, (NOW + dt.timedelta(hours=4)).isoformat(), 33.0),))
        home = {"max_chats": 17, "pace_target_pct": 100}
        self.assertLess(CAP.machine_slots(paced, home, NOW), 11)
        busy = [CAP.Demand("a", queued=7, running=8), CAP.Demand("b", running=3)]
        one = lambda u=paced, h=home, b=busy, **k: CAP.allot([*b, CAP.Demand("c", queued=2, **k)], u, h, NOW)["c"]  # noqa: E731
        self.assertEqual((one(urgent=True), one(), one(urgent=True, paused=True)), (1, 0, 0))
        self.assertEqual(one(urgent=True, h={**home, "max_chats": 11}), 0)
        self.assertEqual(one(CAP.Usage((CAP.Window("five_hour", 100.0),)), urgent=True), 0)

    def test_window_tokens_validation(self):
        errs, warns = C.validate(cfg(capacity={"window_tokens": {"5h": 0, "1d": 5}}))
        self.assertIn("capacity.window_tokens.5h: expected a positive whole number of tokens", errs)
        self.assertTrue(any("1d" in w for w in warns))


if __name__ == "__main__":
    unittest.main()


class WeeklyStopNoteTest(unittest.TestCase):
    """At the weekly stop the main chat hears it once per weekly reset."""
    def test_once_per_reset(self):
        import tempfile
        from pathlib import Path
        from unittest import mock
        from agentrykit import home as H
        from agentrykit import home_tick as HT
        with tempfile.TemporaryDirectory() as d, mock.patch.object(HT, "home_dir", return_value=Path(d)), \
                mock.patch.object(H, "say") as say:
            off = {"weekly_cap": 0}
            u = CAP.Usage((CAP.Window("7d", 99.0, "2026-12-21T07:30:00+05:30"),))
            self.assertTrue(HT._weekly_stop_note(u, off, NOW))
            self.assertIn("Weekly usage is at 99%", say.call_args.args[0])
            self.assertEqual(HT._weekly_stop_note(u, off, NOW), [])
            nxt = CAP.Usage((CAP.Window("7d", 99.0, "2026-12-28T07:30:00+05:30"),))
            self.assertTrue(HT._weekly_stop_note(nxt, off, NOW))
            self.assertEqual(HT._weekly_stop_note(CAP.Usage((CAP.Window("7d", 50.0),)), off, NOW), [])
            self.assertEqual(say.call_count, 2)
            back = CAP.Usage((CAP.Window("week", 0.0, "2026-12-28T07:30:00+05:30"),))   # reset early, same reset time
            self.assertEqual(HT._weekly_stop_note(back, off, NOW), [])
            self.assertTrue(HT._weekly_stop_note(nxt, off, NOW))
