"""A login that ran out is said once, and once when it is back; the lines that only follow from it stay quiet."""
import datetime as _dt
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_registry import Base  # noqa: E402

from agentrykit import loginguard as LG  # noqa: E402

T0 = 1_800_000_000.0
D = "/acc/one"


def iso(t):
    return _dt.datetime.fromtimestamp(t, _dt.timezone.utc).isoformat().replace("+00:00", "Z")


def said(t, text="done", **kw):
    return {"type": "assistant", "timestamp": iso(t),
            "message": {"model": "claude-x", "content": [{"type": "text", "text": text}]}, **kw}


def refused(t, text="Login reached its time limit · Please run /login", error="authentication_failed"):
    r = said(t, text, isApiErrorMessage=True, error=error)
    r["message"]["model"] = "<synthetic>"
    return r


class Transcripts(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.acc = Path(tmp.name) / "acc"
        (self.acc / "sessions").mkdir(parents=True)

    def chat(self, name, rows, started=T0 - 9999, pid=None, cwd="/w/my.app"):
        pid = pid or os.getpid()
        (self.acc / "sessions" / f"{name}.json").write_text(json.dumps(
            {"pid": pid, "sessionId": name, "name": name, "cwd": cwd, "startedAt": started * 1000}))
        d = self.acc / "projects" / "-w-my-app"
        d.mkdir(parents=True, exist_ok=True)
        f = d / f"{name}.jsonl"
        f.write_text("".join(json.dumps(r) + "\n" for r in rows))
        return f

    def test_the_newest_reply_counts(self):
        self.assertEqual(LG.last_reply(self.chat("a", [said(T0), refused(T0 + 5), {"type": "user"}])), (T0 + 5, True))
        self.assertEqual(LG.last_reply(self.chat("b", [refused(T0), said(T0 + 5)])), (T0 + 5, False))

    def test_other_errors_and_quoted_words_are_not_a_login_that_ran_out(self):
        for r in (refused(T0 + 5, "API Error: 529 Overloaded", "server_error"),
                  refused(T0 + 5, "Your organization has disabled Claude subscription access · Please run /login"),
                  refused(T0 + 5, "Please run /login · API Error: 403 forbidden")):
            self.assertEqual(LG.last_reply(self.chat("a", [said(T0), r])), (T0, False))
        self.assertEqual(LG.last_reply(self.chat("b", [said(T0, "it says: Please run /login")])), (T0, False))

    def test_a_long_transcript_is_read_from_its_end(self):
        f = self.chat("a", [said(T0 - 50, "x" * LG.TAIL), refused(T0)])
        self.assertEqual(LG.last_reply(f), (T0, True))
        self.assertIsNone(LG.last_reply(f.with_name("none.jsonl")))

    def test_live_chats_by_login_without_what_was_said_before_they_started(self):
        self.chat("a", [refused(T0)])
        self.chat("moved", [refused(T0 - 500)], started=T0 - 100)
        self.chat("gone", [refused(T0)], pid=4_000_000)
        got = LG.replies([self.acc / "sessions"], alive=lambda p: p == os.getpid())
        self.assertEqual(got, {str(self.acc): [("a", T0, True)]})


class Alerts(unittest.TestCase):
    def setUp(self):
        self.st, self.told = {}, []

    def look(self, rows, now):
        return LG.check(now, seen={D: rows}, tell=lambda text, owner="": self.told.append(text), state=self.st)

    def test_once_when_out_and_once_when_back(self):
        out = [("Lead", T0, True), ("Dev", T0 + 60, True), ("Old", T0 - 900, False)]
        self.look(out, T0 + 70)
        self.assertEqual(self.told, [])                      # one look is not enough
        for i in range(5):
            self.look(out, T0 + 100 + i * 30)
        self.assertEqual(len(self.told), 1)
        for w in (f"{_dt.datetime.fromtimestamp(T0):%H:%M}", "/login", "Dev, Lead", D):
            self.assertIn(w, self.told[0])
        self.assertNotIn("Old", self.told[0])
        self.look(out, T0 + 30 * 3600)                       # still out after a day: not said again, not forgotten
        self.assertTrue(self.st[D]["out"])
        back = [("Lead", T0 + 6.5 * 3600, False), ("Dev", T0 + 60, True)]
        self.look(back, T0 + 6.5 * 3600)
        self.look(back, T0 + 6.5 * 3600 + 30)
        self.assertEqual(len(self.told), 2)
        self.assertIn("back, after 6 h 30 min", self.told[1])
        self.assertIn("Not heard from since: Dev", self.told[1])

    def test_no_alert_for_an_old_error_or_one_that_passed(self):
        for now in (T0 + 25 * 3600, T0 + 25 * 3600 + 30):
            self.look([("Lead", T0, True)], now)
        self.look([("Lead", T0, True)], T0 + 10)
        self.look([("Lead", T0 + 20, False)], T0 + 40)
        self.look([("Lead", T0 + 50, True)], T0 + 60)        # a new first look, not the second
        self.assertEqual(self.told, [])

    def test_a_chat_that_ends_does_not_end_the_outage(self):
        for t in (10, 40):
            self.look([("Lead", T0, True)], T0 + t)
        LG.check(T0 + 70, seen={}, tell=lambda text, owner="": self.told.append(text), state=self.st)
        self.assertTrue(self.st[D]["out"])
        self.assertEqual(len(self.told), 1)

    def test_quiet_only_while_no_login_of_the_project_answers(self):
        from agentrykit import logins

        def q(dirs, unusable=(), now=T0, st=None):
            L = mock.Mock(dirs=lambda c: dirs, unusable=lambda c: set(unusable))
            with mock.patch.object(logins, "get", lambda: L):
                return LG.quiet({}, now, {D: {"out": T0}} if st is None else st)
        self.assertTrue(q([D]))
        self.assertFalse(q([D, "/acc/two"]))
        self.assertTrue(q([D, "/acc/two"], unusable=["/acc/two"]))
        self.assertFalse(q(["/acc/two"]))
        self.assertFalse(q([D], st={}))
        self.assertFalse(q([D], st={D: {"suspect": True}}))
        self.assertTrue(q([D], st={D: {"back": T0}}, now=T0 + 600))
        self.assertFalse(q([D], st={D: {"back": T0}}, now=T0 + LG.GRACE_SEC))


class Told(Base):
    def test_slack_and_home_and_the_state_is_kept(self):
        from agentrykit import home as H
        from agentrykit import projects as PJ
        box = PJ.home_dir() / "slack-outbox"
        box.mkdir(parents=True)
        with mock.patch.object(H, "say") as say:
            for t in (10, 40, 70):
                LG.check(T0 + t, seen={D: [("Lead", T0, True)]})
            LG.check(T0 + 90, seen={D: [("Lead", T0 + 80, False)]})      # back: nothing for the owner to do
        self.assertEqual(len(list(box.glob("*.json"))), 1)
        self.assertEqual(say.call_count, 2)
        self.assertEqual(LG._load(), {D: {"back": T0 + 90}})

    def test_a_failure_is_said_in_the_tick_log(self):
        with mock.patch.object(LG, "replies", side_effect=OSError("no")):
            self.assertIn("login check failed", LG.tick()[0])


if __name__ == "__main__":
    unittest.main()
