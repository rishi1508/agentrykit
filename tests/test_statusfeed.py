"""The kit chats' status line keeps the usage cache fresh from Claude Code's own rate_limits."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import guard as G
from agentrykit import logins
from agentrykit import statusfeed as F
from agentrykit import statustab as S
from agentrykit import usagewatch as UW

PAYLOAD = {"rate_limits": {"five_hour": {"used_percentage": 57, "resets_at": 1797862200},
                           "seven_day": {"used_percentage": 18, "resets_at": 1798358400}}}


class StatusFeedTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.cache = self.tmp / "usage-cache.json"
        self.acct = self.tmp / ".claude"
        self.acct.mkdir()
        self.env = mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.acct)})
        self.env.start()

    def tearDown(self):
        self.env.stop()

    def test_payload_lands_in_the_cache_and_beats_a_stale_busy_row(self):
        S.store(str(self.acct), {"five": 42, "week": 16}, path=self.cache, now=1000.0)
        S.store(str(self.acct), {"error": "busy", "kind": "busy", "hold_until": 9e9}, path=self.cache, now=1100.0)
        self.assertTrue(F.feed(PAYLOAD, now=3400.0, path=self.cache))
        row = S.read_cache(self.cache)[str(self.acct)]
        self.assertEqual((row["five"], row["week"], row["at"]), (57, 18, 3400.0))
        self.assertNotIn("hold_until", row)
        with mock.patch.object(S, "cache_path", return_value=self.cache):
            r = logins.OneLogin().usage({"claude": {"config_dir": str(self.acct)}}, now=3400.0)["rows"][0]
        self.assertEqual((r["five"], r["five_reset_at"], r["week_reset_at"]), (57, 1797862200.0, 1798358400.0))
        self.assertEqual(S.reset_at(1797862200, 0), 1797862200.0)

    def test_an_older_lower_reading_for_the_same_window_never_lowers_the_cache(self):
        """An idle chat's (or the /usage probe's) 69% kept overwriting the fresh 84%, same reset."""
        now, reset = 1797860000.0, 1797862200
        hi = json.loads(json.dumps(PAYLOAD))
        hi["rate_limits"]["five_hour"]["used_percentage"] = 84
        lo = json.loads(json.dumps(PAYLOAD))
        lo["rate_limits"]["five_hour"]["used_percentage"] = 69
        F.feed(hi, now=now, path=self.cache)
        F.feed(lo, now=now + 60, path=self.cache)                        # an idle chat's status line
        self.assertEqual(S.read_cache(self.cache)[str(self.acct)]["five"], 84)
        S.store(str(self.acct), {"five": 69, "five_reset": reset + 20, "week": 18}, path=self.cache, now=now + 120)
        self.assertEqual(S.read_cache(self.cache)[str(self.acct)]["five"], 84)   # a probe, same window
        S.store(str(self.acct), {"five": 3, "five_reset": reset + 5 * 3600}, path=self.cache, now=reset + 60)
        self.assertEqual(S.read_cache(self.cache)[str(self.acct)]["five"], 3)    # a new window: lower is right
        S.store(str(self.acct), {"five": 5, "five_reset": reset + 5 * 3600}, path=self.cache, now=reset + 120)
        self.assertEqual(S.read_cache(self.cache)[str(self.acct)]["five"], 5)    # higher always lands

    def week(self, pct, t, page=False, reset=1798358400.0):
        """Store one reading of the week at NOW + t; returns the row."""
        S.store(str(self.acct), {"five": 1, "week": pct, "week_reset": reset, **({} if page else {"source": "status line"})},
                path=self.cache, now=1797860000.0 + t)
        return S.read_cache(self.cache)[str(self.acct)]

    def test_an_early_weekly_reset_with_the_same_reset_time_is_taken_on_the_page_s_word(self):
        """Claude can reset a week early (98 -> 0) and keep its reset time; the cache then stayed at 98."""
        self.week(98, 0)
        self.assertEqual(self.week(0, 30)["week"], 98)
        row = self.week(0, 60)                                           # the same source again proves nothing
        self.assertEqual((row["week"], row["doubt"]["week"]), (98, 0))
        self.assertTrue(UW.due(row, 1797860000.0 + 61))                  # so the page is read at once
        self.week(98, 65)                                                # an idle chat in between changes nothing
        row = self.week(0, 80, page=True)
        self.assertEqual(row["week"], 0)
        self.assertNotIn("doubt", row)
        self.assertEqual(self.week(98, 90)["week"], 0)                   # the idle chat's old week does not come back
        row = self.week(1, 110, page=True)
        self.assertEqual(row["week"], 1)
        self.assertNotIn("doubt", row)
        for t, pct in enumerate((3, 7, 12, 16)):                         # and the new week grows as usual
            self.assertEqual(self.week(pct, 200 + t)["week"], pct)

    def test_an_old_week_the_page_has_refuted_is_not_asked_about_again(self):
        """After an early reset an idle chat goes on showing the old week for days."""
        self.week(98, 0)
        self.week(2, 30)
        self.week(2, 40, page=True)
        self.assertIn("doubt", self.week(98, 50))
        row = self.week(3, 60, page=True)
        self.assertEqual((row["week"], row["refuted"]), (3, 98))
        row = self.week(98, 70)
        self.assertEqual(row["week"], 3)
        self.assertNotIn("doubt", row)
        self.assertEqual(self.week(94, 80)["week"], 3)
        self.assertIn("doubt", self.week(40, 90))                        # another figure is news
        self.week(92, 100, page=True), self.week(92, 110, page=True)
        self.assertEqual(self.week(97, 120)["week"], 97)                 # the real week gets there: taken

    def test_a_reading_without_the_5_hour_window_keeps_the_cached_one_until_its_reset(self):
        now = 1797860000.0
        S.store(str(self.acct), {"five": 40, "five_reset": now + 600, "week": 7, "week_reset": 1798358400.0,
                                  "source": "status line"}, path=self.cache, now=now)
        for t, want in ((30, 40), (700, None)):
            S.store(str(self.acct), {"week": 7, "week_reset": 1798358400.0, "source": "status line"}, path=self.cache,
                    now=now + t)
            self.assertEqual(S.read_cache(self.cache)[str(self.acct)].get("five"), want)

    def test_a_wrong_fall_ends_with_the_page_and_the_page_is_not_asked_all_the_time(self):
        self.week(96, 0)
        self.week(0, 30)
        row = self.week(96, 60, page=True)
        self.assertEqual(row["week"], 96)
        self.assertNotIn("doubt", row)
        row = self.week(0, 90)
        self.assertEqual(row["week"], 96)
        self.assertFalse(UW.due(row, 1797860000.0 + 91))
        self.assertTrue(UW.due(row, 1797860000.0 + 60 + 15 * 60))

    def test_a_little_lower_is_an_older_reading_and_needs_no_second_one(self):
        self.week(96, 0)
        row = self.week(95, 30)
        self.assertEqual(row["week"], 96)
        self.assertNotIn("doubt", row)

    def test_without_the_page_a_fall_is_believed_after_two_hours(self):
        self.week(96, 0)
        for t, want in ((60, 96), (5000, 96), (7261, 2)):
            self.assertEqual(self.week(2, t)["week"], want, t)

    def test_a_week_past_its_reset_falls_at_once(self):
        S.store(str(self.acct), {"week": 96, "week_reset": 1000.0}, path=self.cache, now=500.0)
        S.store(str(self.acct), {"week": 0, "week_reset": 9000.0}, path=self.cache, now=1001.0)
        self.assertEqual(S.read_cache(self.cache)[str(self.acct)]["week"], 0)

    def test_a_reading_without_the_week_keeps_the_known_one(self):
        S.store(str(self.acct), {"five": 5, "week": 96, "week_reset": 9000.0}, path=self.cache, now=500.0)
        F.feed({"rate_limits": {"five_hour": {"used_percentage": 6}}}, now=600.0, path=self.cache)
        row = S.read_cache(self.cache)[str(self.acct)]
        self.assertEqual((row["five"], row["week"]), (6, 96))

    def test_at_most_every_30_s_unless_it_changed(self):
        self.assertTrue(F.feed(PAYLOAD, now=100.0, path=self.cache))
        self.assertFalse(F.feed(PAYLOAD, now=110.0, path=self.cache))
        moved = json.loads(json.dumps(PAYLOAD))
        moved["rate_limits"]["five_hour"]["used_percentage"] = 58
        self.assertTrue(F.feed(moved, now=111.0, path=self.cache))
        self.assertTrue(F.feed(moved, now=142.0, path=self.cache))

    def test_no_rate_limits_stores_nothing(self):
        self.assertFalse(F.feed({"model": {}}, now=1.0, path=self.cache))
        self.assertEqual(S.read_cache(self.cache), {})

    def test_runs_as_the_status_line_and_chains_the_owners_own(self):
        (self.acct / "settings.json").write_text(json.dumps({"statusLine": {"command": "echo mine"}}))
        cmd = json.loads(G.launch_settings())["statusLine"]["command"]
        env = {**os.environ, "CLAUDE_CONFIG_DIR": str(self.acct), "HOME": str(self.tmp),
               "XDG_STATE_HOME": str(self.tmp / "state")}
        out = subprocess.run(cmd, shell=True, input=json.dumps(PAYLOAD), capture_output=True, text=True, env=env,
                             timeout=30)
        self.assertEqual((out.returncode, out.stdout.strip()), (0, "mine"))
        caches = list((self.tmp / "state").rglob("usage-cache.json"))
        self.assertEqual(len(caches), 1)
        self.assertEqual(json.loads(caches[0].read_text())[str(self.acct)]["five"], 57)

    def test_bad_input_never_fails(self):
        out = subprocess.run([sys.executable, "-I", F.__file__], input="not json", capture_output=True, text=True,
                             timeout=30)
        self.assertEqual((out.returncode, out.stdout), (0, ""))


if __name__ == "__main__":
    unittest.main()
