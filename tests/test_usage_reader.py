"""One usage reader for the machine. Captured /usage screens only; no live /usage call, no real login."""
from __future__ import annotations

import io
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agentrykit import logins
from agentrykit import statustab as S

# What Claude Code's /usage panel shows when it is asked too often.
RATE_LIMITED = """
 ▐▛███▜▌   Claude Code
❯ /usage
  Settings:  Status   Config   Usage

  ✘ The usage page is rate limited until 11:41am

  Esc to cancel
"""
# A login Claude Code turns away (as the chats show it).
REFUSED = """
❯ /usage
  ⎿  API Error: 403 Your organization has disabled Claude subscription access for Claude Code · Use an Anthropic
     API key instead, or ask your admin
"""
NORMAL = """
  Current session
  ███▌                                               7% used
  Resets 5:40am (Asia/Calcutta)

  Current week (all models)
  ██████████████                                     28% used
  Resets Nov 18, 9:30pm (Asia/Calcutta)
"""
AT = time.mktime((2026, 11, 17, 11, 20, 0, 0, 0, -1))


class FakeTmux:
    def __init__(self, screens):
        self.screens, self.calls = list(screens), []

    def __call__(self, *a):
        self.calls.append(a)
        if a[0] == "capture-pane":
            return self.screens.pop(0) if len(self.screens) > 1 else self.screens[0]
        return ""


def probe(screens, timeout=30):
    t, ticks = FakeTmux(screens), iter(range(0, 10000))
    got = S.probe("/x/acc", Path("/tmp"), timeout=timeout, tmux=t, clock=lambda: next(ticks), nap=lambda s: None,
                  trust=False)
    return got, t


class CapturedScreens(unittest.TestCase):
    def test_rate_limited_says_when_and_holds(self):
        r = S.screen_refusal(RATE_LIMITED, AT)
        self.assertEqual(r["kind"], "busy")
        self.assertEqual(r["error"], "Claude's usage page is busy, next read at 11:41")
        self.assertEqual(r["hold_until"] - AT, 21 * 60)

    def test_refused(self):
        self.assertEqual(S.screen_refusal(REFUSED, AT)["kind"], logins.get().refused[0])

    def test_normal_is_no_refusal(self):
        self.assertIsNone(S.screen_refusal(NORMAL, AT))
        self.assertEqual(S.parse_usage(NORMAL)["week"], 28)

    def test_rate_limited_probe_returns_at_once(self):
        got, t = probe(["❯ ", RATE_LIMITED], timeout=10_000)
        self.assertEqual(got["kind"], "busy")
        self.assertLess(sum(1 for c in t.calls if c[0] == "capture-pane"), 4)   # not a 10 000-tick wait
        self.assertEqual(t.calls[-1][0], "kill-session")

    def test_refused_at_startup_returns_before_typing(self):
        got, t = probe([REFUSED], timeout=10_000)
        self.assertEqual(got["kind"], logins.get().refused[0])
        self.assertFalse(any(c[0] == "send-keys" for c in t.calls))

    def test_normal_probe(self):
        got, _ = probe(["starting", "❯ ", NORMAL])
        self.assertEqual((got["five"], got["week"], got["week_reset"]), (7, 28, "Nov 18, 9:30pm"))

    def test_no_input_box_says_so(self):
        got, _ = probe(["loading MCP servers"], timeout=20)
        self.assertEqual(got["error"], "Claude Code didn't open within 20 s")


class OneReader(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.path = Path(self.d.name) / "usage-cache.json"

    def tearDown(self):
        self.d.cleanup()

    def test_gate(self):
        now = 10_000.0
        self.assertTrue(S.may_probe({}, now))
        self.assertFalse(S.may_probe({"tried": now - 599}, now))           # 10 min between automatic reads
        self.assertTrue(S.may_probe({"tried": now - 600}, now))
        self.assertFalse(S.may_probe({"tried": now - 119}, now, force=True))  # r: 2 min
        self.assertTrue(S.may_probe({"tried": now - 121}, now, force=True))
        self.assertFalse(S.may_probe({"tried": 0, "hold_until": now + 60}, now, force=True))  # busy: wait

    def test_busy_keeps_numbers_and_hold_success_clears_it(self):
        S.store("a", {"five": 10, "week": 20}, self.path, now=100)
        S.store("a", S.screen_refusal(RATE_LIMITED, AT), self.path, now=200)
        row = S.read_cache(self.path)["a"]
        self.assertEqual((row["five"], row["kind"], row["at"]), (10, "busy", 100))
        S.store("a", {"five": 11, "week": 21}, self.path, now=300)
        row = S.read_cache(self.path)["a"]
        self.assertNotIn("kind", row)
        self.assertNotIn("hold_until", row)

    def test_two_readers_never_probe_one_login_twice(self):
        calls = []

        def reader(acc, cwd):
            calls.append(acc)
            return {"five": 1, "week": 2}
        S.Refresh(["a", "b"], Path("/tmp"), reader=reader, path=self.path, force=False).wait(5)
        S.Refresh(["a", "b"], Path("/tmp"), reader=reader, path=self.path, force=False).wait(5)   # another tab
        S.Refresh(["a", "b"], Path("/tmp"), reader=reader, path=self.path, force=True).wait(5)    # r at once
        self.assertEqual(sorted(calls), ["a", "b"])

    def test_a_busy_login_is_not_read_and_not_a_failure(self):
        S.store("a", {"five": 3, "week": 4}, self.path, now=time.time() - 3600)
        S.store("a", {"error": "busy", "kind": "busy", "hold_until": time.time() + 600}, self.path,
                now=time.time() - 1200)
        calls = []
        r = S.Refresh(["a"], Path("/tmp"), reader=lambda a, c: calls.append(a) or {}, path=self.path, force=True)
        r.wait(5)
        self.assertEqual((calls, r.failed), ([], {}))

    def test_usage_line_for_other_tools(self):
        S.store("/h/.claude-agents", {"five": 17, "five_reset": "3:40pm", "week": 17, "week_reset": "Nov 18, 9:30pm"},
                self.path, now=1000)
        S.store("/h/.claude-agents", S.screen_refusal(RATE_LIMITED, AT), self.path, now=2000)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(S, "cache_path", return_value=self.path), redirect_stdout(out), redirect_stderr(err):
            S._usage_cmd(SimpleNamespace(account=["/h/.claude-agents"], read=False, force=False, line=True))
        self.assertEqual(out.getvalue(), "17|3:40pm|17|Nov 18, 9:30pm|1000|busy\n")
        self.assertIn("busy, next read at 11:41", err.getvalue())


if __name__ == "__main__":
    unittest.main()
