"""A --wait-browser ticket waits while a web sign-in it needs is not live; the owner hears once per expiry."""
import datetime as _dt
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agentrykit import dispatch as D
from agentrykit import signins as SI
from test_dispatch import NOW, cfg, starts, ticket


class SigninsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"XDG_STATE_HOME": self.tmp.name})
        self.env.start()
        self.home = Path(self.tmp.name) / "agentrykit" / "_home"
        (self.home / "slack-outbox").mkdir(parents=True)
        self.aws = Path(self.tmp.name) / "aws"
        self.aws.mkdir()
        say = mock.patch("agentrykit.home.say")
        self.say = say.start()
        self.addCleanup(say.stop)
        self.now = _dt.datetime(2026, 12, 18, 20, 0, tzinfo=_dt.timezone.utc)

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def home_heard(self) -> str:
        return " | ".join(c.args[0] for c in self.say.call_args_list)

    def dms(self) -> list[str]:
        return [json.loads(f.read_text())["text"] for f in sorted((self.home / "slack-outbox").glob("*.json"))]

    def test_recorded_sign_in_lives_eight_hours(self):
        SI.mark("hub", True, now=self.now)
        self.assertEqual(SI.dead(["hub"], self.now + _dt.timedelta(hours=7, minutes=59)), {})
        why = SI.dead(["hub"], self.now + _dt.timedelta(hours=8, minutes=12))["hub"]
        self.assertIn("expired at", why)
        self.assertIn("12 min ago", why)

    def test_never_recorded_and_signed_out_are_dead(self):
        self.assertEqual(SI.dead(["hub"], self.now), {"hub": "never recorded"})
        SI.mark("hub", False, now=self.now)
        self.assertEqual(SI.dead(["hub"], self.now), {"hub": "signed out"})

    def test_aws_sso_read_from_the_cli_cache(self):
        (self.aws / "a.json").write_text(json.dumps({"accessToken": "x", "expiresAt": "2026-12-18T21:00:00Z"}))
        (self.aws / "b.json").write_text(json.dumps({"clientId": "no token", "expiresAt": "2027-01-01T00:00:00Z"}))
        self.assertEqual(SI.dead([SI.AWS], self.now, aws_cache=str(self.aws)), {})
        self.assertIn(SI.AWS, SI.dead([SI.AWS], self.now + _dt.timedelta(hours=2), aws_cache=str(self.aws)))

    def test_held_alert_once_per_expiry(self):
        SI.mark("hub", True, now=self.now - _dt.timedelta(hours=9))
        SI.alert_held("webshop", [("T-1322", "P1", "hub"), ("T-1323", "P2", "hub")], self.now)
        SI.alert_held("webshop", [("T-1322", "P1", "hub")], self.now + _dt.timedelta(minutes=5))
        self.assertEqual(len(self.dms()), 1)
        self.assertIn("Please sign in to hub again", self.dms()[0])        # the owner: what to do
        self.assertNotIn("T-1322", self.dms()[0])
        self.assertIn("T-1322 (P1), T-1323 (P2)", self.home_heard())       # Home: the whole story
        self.assertIn("hub sign-in is expired at", self.home_heard())
        SI.mark("hub", True, now=self.now - _dt.timedelta(hours=8, minutes=30))   # a new expiry: a new DM
        SI.alert_held("webshop", [("T-1322", "P1", "hub")], self.now)
        self.assertEqual(len(self.dms()), 2)

    def test_warns_thirty_minutes_before_once(self):
        SI.mark("hub", True, now=self.now)
        self.assertEqual(SI.warn([], self.now + _dt.timedelta(hours=7)), [])
        later = self.now + _dt.timedelta(hours=7, minutes=35)
        self.assertEqual(SI.warn([], later), ["sign-in hub: expiry warning sent"])
        self.assertEqual(SI.warn([], later + _dt.timedelta(minutes=5)), [])
        self.assertIn("runs out at", self.dms()[0])
        self.assertIn("expires in 25 min", self.home_heard())

    def test_warns_for_aws_sso_a_project_lists(self):
        (self.aws / "a.json").write_text(json.dumps({"accessToken": "x", "expiresAt": "2026-12-18T20:20:00Z"}))
        self.assertEqual(SI.warn([SI.AWS], self.now, aws_cache=str(self.aws)), ["sign-in aws-sso: expiry warning sent"])
        self.assertIn("sign in to AWS again", self.dms()[0])
        self.assertIn("aws sso login", self.home_heard())

    def test_dispatch_holds_then_resumes(self):
        c = cfg(dispatch={"browser_signins": ["hub"]})
        q = [ticket(1, needs_browser=True), ticket(2)]
        acts = D.decide(D.Inputs(q, [], [], c, now=NOW, signins_dead={"hub": "never recorded"}))
        held = [x for x in acts if x.ticket == q[0]["id"]][0]
        self.assertEqual(held.act, "skip")
        self.assertTrue(held.reason.startswith("waits for sign-in hub: never recorded"))
        self.assertIn(q[1]["id"], starts(acts))          # a ticket without the browser is not held

    def test_cli_records_and_alert_reads_held_skips(self):
        D._cmd(SimpleNamespace(mark_limited=None, signin="hub", hours=2.0))
        self.assertEqual(SI.dead(["hub"]), {})
        D._cmd(SimpleNamespace(mark_limited=None, signin="hub=none", hours=None))
        self.assertEqual(SI.dead(["hub"]), {"hub": "signed out"})
        acts = [D.Action("skip", "T-9", "developer", reason="waits for sign-in hub: signed out (sign in again)")]
        D._signin_alert(Path(self.tmp.name), {"project": {"name": "webshop"}}, acts, [{"id": "T-9", "priority": "P0"}])
        self.assertIn("webshop: T-9 (P0) held", self.home_heard())


if __name__ == "__main__":
    unittest.main()
