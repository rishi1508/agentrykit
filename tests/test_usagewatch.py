"""The login's /usage is re-read in the background (with backoff), and the top chat hears once when the login
is busy and once when it has room again.
A fake reader only: no network, no real `claude`."""
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_dispatch import cfg  # noqa: E402
from test_settings_controls import env  # noqa: E402

from agentrykit import statustab as S  # noqa: E402
from agentrykit import usagewatch as UW  # noqa: E402

A = "~/.claude-agents"
X = os.path.expanduser
M = 60


class Fake:
    """A /usage reader that answers from a table and counts its calls."""

    def __init__(self, answers=None):
        self.answers, self.calls = answers or {}, []

    def __call__(self, account, cwd):
        self.calls.append(account)
        return dict(self.answers.get(account) or {"five": 10, "five_reset": "5:40am", "week": 20,
                                                  "week_reset": "Nov 30, 9:30pm"})


class DueTest(unittest.TestCase):
    def test_never_read_good_read_failed_read_hold_and_off(self):
        now = 1_000_000.0
        self.assertTrue(UW.due({}, now))
        good = {"five": 1, "at": now - 11 * M, "tried": now - 11 * M}
        self.assertFalse(UW.due(good, now))
        self.assertTrue(UW.due(good, now + M))                                        # 12 min: due
        bad = {"five": 1, "at": now - 3600, "tried": now - 14 * M, "error": "no %"}   # failed 14 min ago
        self.assertFalse(UW.due(bad, now))
        self.assertTrue(UW.due(bad, now + M))                                         # 15 min after the failure
        self.assertFalse(UW.due({**bad, "hold_until": now + 30 * M}, now + M))       # the page said wait longer
        self.assertFalse(UW.due({}, now, every=0))                                    # read_every_min = 0: off

    def test_pick_takes_the_never_read_then_the_oldest(self):
        now = 1_000_000.0
        cache = {"/a": {"at": now - 20 * M, "tried": now - 20 * M},
                 "/b": {"at": now - 40 * M, "tried": now - 40 * M},
                 "/c": {"at": now - M, "tried": now - M}}
        self.assertEqual(UW.pick(["/a", "/b", "/c"], cache, now), "/b")
        self.assertEqual(UW.pick(["/a", "/b", "/c", "/new"], cache, now), "/new")
        self.assertIsNone(UW.pick(["/c"], cache, now))


class TickTest(unittest.TestCase):
    def test_read_once_then_again_when_due_into_the_shared_cache(self):
        c = cfg(claude={"config_dir": A})
        fake = Fake()
        now = time.time()
        self.assertEqual(UW.tick([c, c], now=now, reader=fake, background=False), X(A))
        self.assertIsNone(UW.tick([c, c], now=now + 130, reader=fake, background=False))          # fresh now
        self.assertEqual(fake.calls, [X(A)])                                              # two projects, one read
        row = S.read_cache()[X(A)]
        self.assertEqual((row["five"], row["week"], row["five_reset"], row["week_reset"]),
                         (10, 20, "5:40am", "Nov 30, 9:30pm"))
        self.assertGreater(row["at"], now - 5)                                            # with its read time
        self.assertEqual(UW.tick([c], now=now + 12 * M + 1, reader=fake, background=False), X(A))   # 12 min on

    def test_a_refused_read_keeps_the_numbers_and_backs_off_15_min(self):
        c = cfg(claude={"config_dir": A})
        now = time.time()
        UW.tick([c], now=now, reader=Fake(), background=False)
        busy = Fake({X(A): {"error": "Claude's usage page is busy", "kind": "busy"}})
        self.assertIsNotNone(UW.read_one(X(A), reader=busy, force=True))
        row = S.read_cache()[X(A)]
        self.assertEqual((row["five"], row["error"]), (10, "Claude's usage page is busy"))     # last numbers kept
        self.assertIsNone(UW.tick([c], now=now + 14 * M, reader=busy, background=False))
        self.assertFalse(UW.due(row, row["tried"] + 14 * M))
        self.assertTrue(UW.due(row, row["tried"] + 15 * M))

    def test_a_doubted_week_is_read_with_one_call_else_from_the_screen(self):
        from agentrykit import statustab as S
        text = ("Current session: 3% used · 9m of 5h · resets Dec 23, 11:10pm (Asia/Kolkata)\n"
                "Current week (all models): 0% used · day 4 of 7 · resets Dec 27, 1:30pm (Asia/Kolkata)\n"
                "Current week (Fable): 7% used · resets Dec 27, 1:30pm (Asia/Kolkata)\n")
        run = lambda out: lambda *a, **k: mock.Mock(stdout=out)   # noqa: E731
        want = {"five": 3, "five_reset": "Dec 23, 11:10pm", "week": 0, "week_reset": "Dec 27, 1:30pm"}
        self.assertEqual(S.ask("/x", Path("/"), run(text)), want)
        self.assertIn("error", S.ask("/x", Path("/"), run("I can't do that")))
        for asked, got in ((want, want), ({"error": "no"}, {"week": 9})):
            with mock.patch.object(S, "ask", return_value=asked), mock.patch.object(UW, "_reader", return_value={"week": 9}):
                self.assertEqual(UW._second_reader("/x", Path("/")), got)

    def test_off_reads_nothing(self):
        off = cfg(claude={"config_dir": A}, usage={"read_every_min": 0})
        fake = Fake()
        self.assertIsNone(UW.tick([off], reader=fake, background=False))
        self.assertEqual(fake.calls, [])

    def test_a_reader_that_raises_is_stored_as_a_failed_read(self):
        def boom(account, cwd):
            raise RuntimeError("tmux went away")
        UW.read_one(X(A), reader=boom)
        self.assertEqual(S.read_cache()[X(A)]["error"], "tmux went away")

    def test_the_watcher_runs_it_every_tick(self):
        from agentrykit import watcher as W
        with env() as pe, mock.patch.object(UW, "tick") as t, mock.patch.object(UW, "notify_once", return_value=[]):
            from agentrykit import config as C
            c = C.load(pe.root).data
            W.usage_once(pe.root, c)
            t.assert_called_once_with([c])


def rd(five, week=20, age_min=0, now=None, five_in_h=None):
    now = now or time.time()
    return {"five": five, "week": week, "at": now - age_min * M, "five_reset_at": None if five_in_h is None else now + five_in_h * 3600, "week_reset_at": None}


class AllBusyTest(unittest.TestCase):
    def plan(self, c, data, now):
        from agentrykit import logins
        rows = {k: {**r, "five_reset": r["five_reset_at"], "week_reset": r["week_reset_at"]} for k, r in data.items()}
        return {"rows": [logins._usage_row(c, d, rows.get(X(d)), now) for d in [c["claude"]["config_dir"]]]}

    def test_one_odd_low_reading_sends_no_room_full_pair(self):
        """One reading of 69% between two of 85% is not room again."""
        now = time.time()
        c = cfg(claude={"config_dir": A})
        posts = []
        with tempfile.TemporaryDirectory() as st:
            busy = self.plan(c, {X(A): rd(84, now=now, five_in_h=1)}, now)
            UW.notify_once(Path(st), c, Path(st), now=now, post=posts.append, plan=busy)
            odd = self.plan(c, {X(A): rd(69, now=now, five_in_h=1)}, now)
            UW.notify_once(Path(st), c, Path(st), now=now + 60, post=posts.append, plan=odd)
            busy = self.plan(c, {X(A): rd(85, now=now, five_in_h=1)}, now)
            UW.notify_once(Path(st), c, Path(st), now=now + 120, post=posts.append, plan=busy)
            UW.notify_once(Path(st), c, Path(st), now=now + 600, post=posts.append, plan=odd)
            self.assertEqual(len(posts), 1, posts)                     # the odd 69% came and went: said nothing
            UW.notify_once(Path(st), c, Path(st), now=now + 700, post=posts.append, plan=odd)
            self.assertEqual(len(posts), 1)                            # the 600 s 'room' only started the hold

    def test_off_and_not_known(self):
        now = time.time()
        c = cfg(claude={"config_dir": A})
        self.assertIsNone(UW.all_busy(c, now, self.plan(c, {}, now)))                          # never read
        off = cfg(claude={"config_dir": A}, usage={"all_busy_pct": 0})
        with tempfile.TemporaryDirectory() as st:
            self.assertEqual(UW.notify_once(Path(st), off, Path(st), post=self.fail,
                                            plan=self.plan(off, {X(A): rd(99, now=now)}, now)), [])

    def test_room_at_once_when_the_window_reset_passed(self):
        now = time.time()
        c = cfg(claude={"config_dir": A})
        posts = []
        with tempfile.TemporaryDirectory() as st:
            UW.notify_once(Path(st), c, Path(st), now=now, post=posts.append,
                           plan=self.plan(c, {X(A): rd(90, now=now, five_in_h=0.5)}, now))
            later = now + 1900
            fresh = self.plan(c, {X(A): rd(2, now=later, five_in_h=5)}, later)
            UW.notify_once(Path(st), c, Path(st), now=later, post=posts.append, plan=fresh)
            self.assertEqual(len(posts), 2)
            self.assertIn("room again", posts[1])


if __name__ == "__main__":
    unittest.main()
