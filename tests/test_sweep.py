"""ak sweep: evidence-based board moves (commit on main, live tag) and the drift report."""
import datetime as dt
import unittest
from unittest import mock

from agentrykit import sweep as SW
from agentrykit._ccommon import load_config

from c_helpers import TempRepo, sh


class SweepTest(unittest.TestCase):
    def setUp(self):
        self.repo = TempRepo("")
        self.root = self.repo.root
        self.cfg = load_config(self.root)
        from agentrykit import board as B
        self.board = B.Board(B.kit_state_dir(self.root, self.cfg))
        self.told: list[str] = []
        p = mock.patch.object(SW, "tell_top", lambda root, cfg, body: self.told.append(body) or "test")
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(self.repo.cleanup)

    def commit(self, msg):
        self.repo.commit_on(self.root, "app.txt", msg + "\n", msg)

    def tag(self, name):
        sh(f"git tag {name}", self.root)

    def status(self, t):
        return self.board.get(t["id"])["status"]

    def test_merged_ticket_moves_to_review_once(self):
        t = self.board.add("developer", "Fix the thing", status="in-progress")
        n = t["id"].split("-")[1]
        other = self.board.add("developer", "Another", status="in-progress")
        self.commit(f"fix(T-{n}): the thing")
        self.commit(f"chore: T-{n}0 is a different ticket")
        lines, _ = SW.run_once(self.root, self.cfg)
        self.assertEqual(self.status(t), "review")
        self.assertEqual(self.status(other), "in-progress")
        self.assertIn("board sweep: merged ", self.board.get(t["id"])["notes"][-1]["text"])
        self.assertIn("on main; ships in the next release", lines[0])
        self.assertEqual(self.board.get(t["id"])["notes"][-1]["by"], "board sweep")

    def test_review_ticket_in_a_live_tag_goes_done_and_a_device_ticket_waits(self):
        a = self.board.add("developer", "Fix the chart colours", status="review")
        b = self.board.add("developer", "Keyboard covers the input", status="review")
        c = self.board.add("developer", "New screen", status="review")
        self.commit(f"fix({a['id']}): colours")
        self.commit(f"fix({b['id']}): keyboard")
        self.tag("v1.2.0")
        self.commit(f"feat({c['id']}): screen")
        self.tag("v1.3.0")
        SW.set_live(self.root, self.cfg, "v1.2.0")
        SW.run_once(self.root, self.cfg)
        self.assertEqual(self.status(a), "done")
        self.assertEqual(self.board.get(a["id"])["notes"][-1]["text"], "board sweep: shipped in v1.2.0 (live)")
        self.assertEqual(self.status(b), "review")
        self.assertIn("waiting for the owner's phone check (device-verified rule)",
                      self.board.get(b["id"])["notes"][-1]["text"])
        self.assertEqual(self.status(c), "review")
        self.assertEqual(self.board.get(c["id"])["notes"][-1]["text"], "board sweep: in v1.3.0; done when it's live")
        nb, nc = len(self.board.get(b["id"])["notes"]), len(self.board.get(c["id"])["notes"])
        SW.run_once(self.root, self.cfg)
        self.assertEqual((len(self.board.get(b["id"])["notes"]), len(self.board.get(c["id"])["notes"])), (nb, nc),
                         "notes are never repeated")

    def test_release_category_and_parked_tickets_are_never_moved(self):
        r = self.board.add("ops", "Release 1.2", status="in-progress", category="release")
        p = self.board.add("developer", "Parked", status="parked")
        self.commit(f"chore({r['id']}): bump")
        self.commit(f"wip({p['id']})")
        SW.run_once(self.root, self.cfg)
        self.assertEqual((self.status(r), self.status(p)), ("in-progress", "parked"))

    def test_drift_lines_and_post_wording(self):
        SW.set_live(self.root, self.cfg, "v4.0.8")
        now = dt.datetime.now().astimezone()
        old = (now - dt.timedelta(hours=30)).isoformat(timespec="seconds")
        tickets = [
            {"id": "T-1", "status": "triaged", "title": "Ship it in 3.72.1", "updated": now.isoformat(), "notes": []},
            {"id": "T-2", "status": "triaged", "title": "Ship 3.72.1 and 4.0.9", "updated": now.isoformat(), "notes": []},
            {"id": "T-3", "status": "blocked", "title": "Which colour?", "updated": old,
             "notes": [{"at": old, "by": "dev", "text": "need an answer"}]},
            {"id": "T-4", "status": "in-progress", "title": "Slow work", "updated": old, "notes": []},
            {"id": "T-5", "status": "review", "title": "Unmerged", "updated": old, "notes": []},
            {"id": "T-6", "status": "in-progress", "title": "Umbrella", "updated": old,
             "notes": [{"at": old, "by": "m", "text": "build ticket T-7"}]},
            {"id": "T-7", "status": "in-progress", "title": "Child", "updated": now.isoformat(), "notes": []},
        ]
        moves, drift = SW.plan(self.root, self.cfg, tickets, now=now)
        self.assertEqual(moves, [])
        self.assertIn("T-1 [triaged] names 3.72.1 but v4.0.8 is live: Ship it in 3.72.1", drift)
        self.assertFalse(any(d.startswith("T-2 ") for d in drift), "names a newer release too")
        self.assertTrue(any(d.startswith("T-3 BLOCKED 30.0 h: Which colour? | last: ") and "need an answer" in d
                            for d in drift), drift)
        self.assertIn("T-4 in-progress, no update for 30 h: Slow work", drift)
        self.assertIn("T-5 in review 30 h, no commit on main: Unmerged", drift)
        self.assertFalse(any(d.startswith("T-6 ") for d in drift), "an umbrella is as fresh as its child")
        body = SW.drift_body(drift, 2, now.replace(hour=9, minute=5))
        self.assertTrue(body.startswith("**Board drift** (09:05, ak sweep; auto-moved 2 ticket(s)). "
                                        "Fix these on the board:\n- "), body)

    def test_report_written_and_posted_only_when_it_changes(self):
        self.board.add("developer", "Which colour?", status="blocked")
        SW.run_once(self.root, self.cfg)
        self.assertEqual(len(self.told), 1)
        self.assertIn("BLOCKED", (self.repo.state / "watch" / "board-drift.txt").read_text())
        SW.run_once(self.root, self.cfg)
        self.assertEqual(len(self.told), 1, "same report: no second post")

    def test_dry_run_changes_nothing(self):
        t = self.board.add("developer", "Fix", status="in-progress")
        self.commit(f"fix({t['id']})")
        lines, _ = SW.run_once(self.root, self.cfg, dry=True)
        self.assertEqual(len(lines), 1)
        self.assertEqual(self.status(t), "in-progress")
        self.assertFalse((self.repo.state / "watch" / "board-drift.txt").exists())

    def test_set_live_refuses_a_non_tag_and_due_needs_enabled(self):
        with self.assertRaises(ValueError):
            SW.set_live(self.root, self.cfg, "latest")
        self.assertFalse(SW.due(self.root, self.cfg, at=1000))
        self.cfg.setdefault("sweep", {})["enabled"] = True
        self.assertTrue(SW.due(self.root, self.cfg, at=1000))
        self.assertFalse(SW.due(self.root, self.cfg, at=1300))
        self.assertTrue(SW.due(self.root, self.cfg, at=1601))

    def test_tell_top_falls_back_to_delivery_when_the_channel_is_off(self):
        mock.patch.stopall()
        from agentrykit import channel as CH, watcher as W
        with mock.patch.object(CH, "enabled", lambda cfg: False), \
                mock.patch.object(W, "deliver", lambda root, cfg, text: "outbox") as _:
            self.assertEqual(SW.tell_top(self.root, self.cfg, "x"), "outbox")
        with mock.patch.object(CH, "enabled", lambda cfg: True), mock.patch.object(CH, "post") as post:
            self.assertEqual(SW.tell_top(self.root, self.cfg, "x"), "channel")
            self.assertEqual(post.call_args.kwargs["sender"], "Board Sweep")


if __name__ == "__main__":
    unittest.main()
