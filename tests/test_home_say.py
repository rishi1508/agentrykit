"""`ak home say`: a message for Home's main chat is typed when it is quiet, else queued in
_home/outbox/_main/main for the machine ticker, in order, one line, and logged."""
import json
import os
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_registry import Base  # noqa: E402

from agentrykit import home as H  # noqa: E402
from agentrykit import home_tick as HT  # noqa: E402
from agentrykit import projects as PJ  # noqa: E402
from agentrykit import chatpane as CP  # noqa: E402
from agentrykit import watcher as W  # noqa: E402

PANE = {"pane": "%9", "pid": "123", "dead": False, "cmd": "agentrykit launch main"}


class HomeSayTest(Base):
    def setUp(self):
        super().setUp()
        self.sent = []
        self.why = ""                 # what type_message answers: "" = typed
        self.p = [mock.patch.object(CP, "home_pane", side_effect=lambda: PANE),
                  mock.patch.object(W, "type_message",
                                    side_effect=lambda p, t, **k: self.why or self.sent.append((p, t)) or "")]
        for x in self.p:
            x.start()

    def tearDown(self):
        for x in self.p:
            x.stop()
        super().tearDown()

    def queue(self) -> list[dict]:
        return PJ.outbox("_main").get("main", [])

    def log(self) -> list[dict]:
        f = PJ.home_dir() / "logs" / "home-say.jsonl"
        return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []

    def test_quiet_home_gets_it_typed(self):
        rc, out, err = self.ak("home", "say", "hello", "--from", "slack")
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.strip(), "typed into the Home chat")
        self.assertEqual(self.sent, [("%9", "[slack] hello")])
        self.assertEqual(self.queue(), [])

    def test_without_from_it_is_signed_like_projects_say(self):
        self.assertEqual(H.say("hi"), "typed")
        self.assertEqual(self.sent, [("%9", f"[{PJ.signer()}] hi")])

    def test_a_draft_or_owner_typing_queues_it(self):
        self.why = "an unsent draft is on its input line"
        rc, out, err = self.ak("home", "say", "hello", "--from", "slack")
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.strip(), "queued; Assistant gets it on a later pass of the machine ticker "
                                      "(an unsent draft is on its input line)")
        self.assertEqual(self.sent, [])
        self.assertEqual([(m["by"], m["text"]) for m in self.queue()], [("slack", "hello")])

    def test_a_message_that_may_sit_on_the_line_is_queued_pending(self):
        """As `ak projects say`: a result that may leave our text on the line queues it pending."""
        for why in (W.LEFT, "not sent: x; the input line was left as it is", "an unsent draft is on its input line"):
            self.why = why
            H.say("hello", "slack")
            self.assertEqual(self.queue()[-1].get("pending", False), why != "an unsent draft is on its input line")
            PJ.home_dir().joinpath("outbox", "_main", "main").unlink()

    def test_no_home_session_queues_it(self):
        with mock.patch.object(CP, "home_pane", return_value=None):
            rc, out, err = self.ak("home", "say", "hello", "--from", "slack")
        self.assertEqual(rc, 0, err)
        self.assertIn("queued;", out)
        self.assertEqual(len(self.queue()), 1)

    def test_order_kept_and_the_ticker_drains_oldest_first(self):
        self.why = "the owner typed in the last 20 s"
        self.assertTrue(H.say("first", "slack").startswith("queued"))
        self.why = ""                                  # Home is quiet now, but "first" still waits
        self.assertTrue(H.say("second", "slack").startswith("queued"))
        self.assertEqual(self.sent, [])
        self.assertEqual([m["text"] for m in self.queue()], ["first", "second"])
        did = HT._deliver_home()
        self.assertEqual(did, ["Home: typed 2 waiting message(s) into the main chat"])
        self.assertEqual(self.sent, [("%9", "[slack] first"), ("%9", "[slack] second")])
        self.assertEqual(self.queue(), [])

    def test_urgent_is_tried_again_and_goes_before_the_waiting_ones(self):
        self.why = "an unsent draft is on its input line"
        H.say("old", "garden")
        naps = []
        with mock.patch("agentrykit.projects.time.sleep", side_effect=lambda s: naps.append(s) or setattr(self, "why", "")):
            rc, out, err = self.ak("home", "say", "now!", "--from", "slack", "--urgent")
        self.assertEqual((rc, out.strip()), (0, "typed into the Home chat"), err)
        self.assertEqual(naps, [PJ.URGENT_GAP_SEC])
        self.assertEqual(self.sent, [("%9", "[slack] now!")])
        self.assertEqual([m["text"] for m in self.queue()], ["old"])       # another sender's: keeps its own timing
        self.assertEqual([e["verb"] for e in self.log()][-3:], ["say", "say-not-sent", "say-delivered"])

    def test_urgent_with_no_home_chat_waits_without_tries(self):
        with mock.patch.object(CP, "home_pane", return_value=None), \
                mock.patch("agentrykit.projects.time.sleep", side_effect=AssertionError):
            self.assertEqual(H.say("now!", "slack", urgent=True), f"queued: {PJ.NO_CHAT}")
        self.assertTrue(self.queue()[0]["urgent"])

    def test_urgent_in_the_owners_name_is_refused_not_dropped_later(self):
        with self.assertRaisesRegex(PJ.ActError, "names the owner"):
            H.say("now!", "the owner", urgent=True)
        self.assertEqual((self.sent, self.queue()), ([], []))

    def test_multi_line_text_becomes_one_line(self):
        H.say("line one\n  line two\r\nthree", "slack")
        self.assertEqual(self.sent, [("%9", "[slack] line one line two three")])

    def test_each_call_is_logged(self):
        H.say("a", "slack")
        self.why = "an unsent draft is on its input line"
        H.say("b", "slack")
        self.why = ""
        HT._deliver_home()
        got = [(e["verb"], e["args"], e["after"]["delivered"]) for e in self.log()]
        self.assertEqual(got, [("say", ["main", "a"], "typed"), ("say", ["main", "b"], "queued"),
                               ("say-delivered", ["main", "b"], "typed")])

    def test_empty_message_is_refused(self):
        rc, out, err = self.ak("home", "say", "  ")
        self.assertEqual(rc, 2)
        self.assertIn("empty", err)


class HomeFlushBetweenTicks(HomeSayTest):
    """Between the ticker's passes, the Home queue is tried every few seconds, so a message queued while
    the owner typed goes in soon after 20 s of quiet, not at the next full pass."""

    def idle(self, seconds: float) -> int:
        t = {"now": 0.0}
        flushes = []
        real = HT._deliver_home
        with mock.patch.object(HT, "_deliver_home", side_effect=lambda *a, **k: flushes.append(t["now"]) or real()):
            HT._idle(seconds, {"now": False}, clock=lambda: t["now"],
                     sleep=lambda s: t.update(now=t["now"] + s))
        return len(flushes)

    def test_a_queued_message_goes_in_between_passes_once_home_is_quiet(self):
        self.why = "the owner typed 3 s ago"
        H.say("first", "slack")                          # queued: the owner is typing
        self.why = ""                                    # now quiet
        self.assertGreaterEqual(self.idle(30), 1)
        self.assertEqual(self.sent, [("%9", "[slack] first")])
        self.assertEqual(self.queue(), [])

    def test_an_empty_queue_costs_nothing_between_passes(self):
        self.assertEqual(self.idle(30), 0)

    def test_tried_every_flush_period_while_home_stays_busy(self):
        self.why = "the owner typed 3 s ago"
        H.say("first", "slack")
        n = self.idle(30)
        self.assertTrue(30 / HT.HOME_FLUSH_SEC - 5 <= n <= 30 / HT.HOME_FLUSH_SEC + 1, n)
        self.assertEqual(self.sent, [])
        self.assertEqual(len(self.queue()), 1)


class HomeIsQuickToAnswer(HomeSayTest):
    """Home deliveries wait for 1 s of owner quiet, not
    the 20 s project chats get, and a queued one is retried every second. A draft is still never typed over."""

    def test_say_and_the_queue_use_a_1_s_quiet(self):
        seen = []
        with mock.patch.object(W, "type_message", side_effect=lambda p, t, **k: seen.append(k.get("cfg")) or ""), \
                mock.patch.object(W, "_send_tmux", side_effect=lambda p, t, **k: seen.append(k.get("cfg")) or True):
            H.say("now", "slack")
            H.say("x", "slack")
            (PJ.home_dir() / "outbox" / H.OUTBOX_KEY).mkdir(parents=True, exist_ok=True)
            (PJ.home_dir() / "outbox" / H.OUTBOX_KEY / H.OUTBOX_ROLE).write_text(
                json.dumps({"at": "x", "by": "slack", "text": "queued"}) + "\n")
            HT._deliver_home()
        self.assertTrue(seen)
        self.assertTrue(all(W._owner_quiet_s(c) == 1 for c in seen), seen)

    def test_home_looks_twice_0_3_s_apart_project_chats_3_s(self):
        """The empty-line double look is 0.3 s apart for Home."""
        naps = []
        with mock.patch.dict(os.environ), mock.patch.object(W, "_look", return_value=("", 1)), \
                mock.patch.object(W, "owner_active", return_value=""):
            os.environ.pop("AGENTRYKIT_QUIET_GAP", None)
            self.assertEqual(W.send_problem("%1", cfg=H.QUIET_CFG, sleep=naps.append), "")
            W.send_problem("%1", cfg={}, sleep=naps.append)
        self.assertEqual(naps, [0.3, 3.0])

    def test_a_queued_message_is_retried_every_second(self):
        self.why = "the owner typed 1 s ago"
        H.say("first", "slack")
        n = HomeFlushBetweenTicks.idle(self, 30)
        self.assertTrue(25 <= n <= 31, n)

    def test_a_draft_is_still_never_typed_over(self):
        self.why = "the input line holds the owner's draft"
        H.say("hello", "slack")
        HomeFlushBetweenTicks.idle(self, 10)
        self.assertEqual(self.sent, [])
        self.assertEqual(len(self.queue()), 1)
