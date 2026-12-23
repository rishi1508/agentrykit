"""Home morning digest: _home/digest.md from each project's recorded overnight facts (board notes and
status changes, merges, main-check results, urgent channel posts, `ak home say`), since a cutoff; newest first,
one short section per project; built by the machine ticker at [home] digest_hour and by `ak home digest`."""
import datetime as dt
import json
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_registry import Base  # noqa: E402

from agentrykit import board as B  # noqa: E402
from agentrykit import digest as DG  # noqa: E402
from agentrykit import registry as R  # noqa: E402
from agentrykit._ccommon import state_dir  # noqa: E402

TZ = dt.datetime.now().astimezone().tzinfo


def at(day: int, h: int, m: int = 0) -> dt.datetime:
    return dt.datetime(2026, 12, day, h, m, tzinfo=TZ)


class PureTest(Base):
    def test_cutoff_is_18h_yesterday_then_the_last_digest(self):
        self.assertEqual(DG.cutoff(at(15, 7)), at(14, 18))
        DG.build(at(15, 7, 5))
        self.assertEqual(DG.cutoff(at(16, 7)), at(15, 7, 5))

    def test_due_once_a_day_after_the_hour(self):
        self.assertFalse(DG.due(at(15, 6, 59), 7))
        self.assertTrue(DG.due(at(15, 7, 0), 7))
        DG.build(at(15, 7, 0))
        self.assertFalse(DG.due(at(15, 9), 7))
        self.assertTrue(DG.due(at(16, 7, 1), 7))
        self.assertFalse(DG.due(at(16, 8), -1))          # -1 = never

    def test_due_reads_home_digest_hour(self):
        self.assertEqual(R.HOME_FIELDS["digest_hour"][1], 7)
        R.set_home("digest_hour", "9")
        self.assertFalse(DG.due(at(15, 8)))
        self.assertTrue(DG.due(at(15, 9)))

    def test_events_kept_are_merges_and_main_checks_noise_dropped(self):
        evs = [{"ts": "2026-12-15T01:00:00+00:00", "kind": "merged", "tickets": ["T-3"], "head": "abcdef1234567"},
               {"ts": "2026-12-15T02:00:00+00:00", "kind": "main_check_red", "sha": "123456789abc", "tickets": ["T-3"]},
               {"ts": "2026-12-15T02:30:00+00:00", "kind": "slot_reniced"},
               {"ts": "2026-12-13T02:30:00+00:00", "kind": "merged", "tickets": ["T-1"]}]
        texts = [t for _, t in DG.event_facts(evs, dt.datetime(2026, 12, 14, 18, tzinfo=dt.timezone.utc))]
        self.assertEqual(texts, ["merged T-3 (abcdef123)", "MAIN CHECK RED at 123456789 (merged in range: T-3)"])

    def test_only_urgent_posts_are_alerts(self):
        posts = [{"at": "2026-12-15T03:00", "from": "ak main check", "body": "main is red", "urgent": True},
                 {"at": "2026-12-15T03:01", "from": "dev-1", "body": "hi", "urgent": False}]
        self.assertEqual([t for _, t in DG.alert_facts(posts, at(14, 18))], ["ALERT from ak main check: main is red"])

    def test_section_is_newest_first_and_capped(self):
        facts = [(at(15, 1, i), f"fact {i}") for i in range(DG.MAX_LINES + 3)]
        s = DG.section("alpha", facts, at(15, 7))
        lines = s.splitlines()
        self.assertEqual(lines[2], f"- 01:{DG.MAX_LINES + 2:02d} fact {DG.MAX_LINES + 2}")
        self.assertEqual(lines[-1], "- … 3 older")

    def test_since_accepts_hhmm_and_iso(self):
        self.assertEqual(DG.parse_since("18:00", at(15, 7)), at(14, 18))
        self.assertEqual(DG.parse_since("06:30", at(15, 7)), at(15, 6, 30))
        self.assertEqual(DG.parse_since(at(14, 20).isoformat(), at(15, 7)), at(14, 20))
        with self.assertRaises(ValueError):
            DG.parse_since("soon", at(15, 7))


class BuildTest(Base):
    def setUp(self):
        super().setUp()
        self.a, self.b = self.kit_only("alpha"), self.kit_only("beta")
        R.ensure(self.a)
        R.ensure(self.b)

    def fixture(self):
        board = B.board_for(self.a)
        with mock.patch.object(B, "now", return_value=at(14, 12).isoformat()):
            board.add("developer", "old work")                         # T-1 added before the cutoff
        with mock.patch.object(B, "now", return_value=at(15, 2).isoformat()):
            board.update("T-1", status="review", note="tests green")
        events = state_dir(self.a) / "events.jsonl"
        events.write_text("".join(json.dumps(e) + "\n" for e in [
            {"ts": at(15, 3).astimezone(dt.timezone.utc).isoformat(), "kind": "merged", "tickets": ["T-1"], "head": "f" * 40},
            {"ts": at(15, 4).astimezone(dt.timezone.utc).isoformat(), "kind": "main_check_green", "sha": "e" * 40}]))
        ch = state_dir(self.a) / "channel"
        ch.mkdir(parents=True, exist_ok=True)
        (ch / "channel.jsonl").write_text(json.dumps({"id": "x", "at": "2026-12-15T05:00", "from": "ak main check",
                                                      "to": [], "body": "disk full", "urgent": True}) + "\n")
        say = DG.CAP.home_state_dir() / "logs" / "home-say.jsonl"
        say.parent.mkdir(parents=True, exist_ok=True)
        say.write_text("".join(json.dumps(e) + "\n" for e in [
            {"at": at(15, 6).astimezone(dt.timezone.utc).isoformat(), "by": "slack", "verb": "say",
             "args": ["main", "ship it?"]},
            {"at": at(15, 6, 1).astimezone(dt.timezone.utc).isoformat(), "by": "slack", "verb": "say-delivered",
             "args": ["main", "ship it?"]}]))

    def test_build_writes_one_section_per_project_newest_first(self):
        self.fixture()
        f, text = DG.build(at(15, 7))
        self.assertEqual(f, DG.digest_file())
        self.assertEqual(f.read_text(), text)
        alpha = text.split("## alpha\n\n", 1)[1].split("\n\n", 1)[0].splitlines()
        self.assertEqual(alpha[0], "- 05:00 ALERT from ak main check: disk full")
        self.assertEqual(alpha[1], "- 04:00 main check green at eeeeeeeee")
        self.assertEqual(alpha[2], "- 03:00 merged T-1 (fffffffff)")
        self.assertTrue(alpha[3].startswith("- 02:00 T-1 "), alpha)
        self.assertTrue(any("tests green" in x for x in alpha), alpha)
        self.assertNotIn("added (new)", text)                         # before the cutoff
        self.assertIn("## Home (ak home say)\n\n- 06:00 [slack] ship it?\n", text)
        self.assertEqual(text.count("ship it?"), 1)                   # delivery lines are not posts
        self.assertIn("Quiet: beta.", text)
        self.assertIn("covering since 2026-12-14 18:00", text)

    def test_the_next_digest_starts_where_the_last_ended(self):
        self.fixture()
        DG.build(at(15, 7))
        text = DG.build(at(16, 7))[1]
        self.assertNotIn("merged T-1", text)
        self.assertIn("Nothing was recorded in this window.", text)

    def test_ak_home_digest_builds_now(self):
        self.fixture()
        rc, out, err = self.ak("home", "digest", "--since", at(14, 18).isoformat(), "--print")
        self.assertEqual(rc, 0, err)
        self.assertIn("merged T-1", out)
        self.assertTrue(DG.digest_file().is_file())
        rc, out, err = self.ak("home", "digest", "--since", "later")
        self.assertEqual(rc, 2)
        self.assertIn("not a time", err)

    def test_the_ticker_builds_it_when_due(self):
        from agentrykit import home_tick as HT, logins
        self.fixture()
        with mock.patch.object(DG, "due", return_value=True), mock.patch.object(DG, "build", return_value=(Path("d"), "")) as b, \
                mock.patch.object(HT, "snapshot", side_effect=lambda p: {"key": p.key, "missing": True, "priority": "normal",
                                                                          "paused": False, "name": p.name, "root": str(p.root)}), \
                mock.patch.object(HT, "_deliver_home", return_value=[]), \
                mock.patch.object(logins.get(), "home_chat", return_value=[]), \
                mock.patch("agentrykit.usagewatch.tick", return_value=None):
            did = HT.tick(at(15, 7))
        b.assert_called_once()
        self.assertIn("wrote the morning digest: d", did)
