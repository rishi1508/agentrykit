"""A chat that ends after `ak retire` (claude exits 143 on our SIGTERM) must not have its ticket requeued
as a dead chat, and the review backlog must count squash-merged tickets as shipped.

Before: dispatch logged "its chat is gone", requeued tickets the worker had already set to review/done/parked, and
after 3 of those blocked them. A squash train leaves 'Squash agentrykit/T-n' on main and no merge
ancestry, so `shipped_reviews` never saw those tickets as shipped and the review backlog held 10 developer
tickets until someone added "ships in" notes by hand."""
import json
import os
import unittest
from unittest import mock

from agentrykit import board as B
from agentrykit import dispatch as DP
from agentrykit import launch as L
from agentrykit import util
from test_after_reboot import Base
from test_dispatch import NOW, cfg, ticket


def _inputs(retired, live=frozenset({"%1"})):
    ip = [ticket(5, status="in-progress", owner="dev", claim={"at": "2026-01-10T11:00:00+00:00", "pane": "%3"})]
    return DP.Inputs([], ip, [], cfg(), now=NOW, live_panes=set(live), retired=set(retired))


class DecideRetired(unittest.TestCase):
    def test_a_chat_that_retired_itself_is_requeued_without_a_death_reason(self):
        (a,) = DP.decide(_inputs({"T-5"}))
        self.assertEqual((a.act, a.ticket), ("requeue", "T-5"))
        self.assertTrue(a.reason.startswith(DP.RETIRED), a.reason)
        self.assertNotIn("is gone", a.reason)

    def test_a_pane_that_vanished_on_its_own_still_reads_as_gone(self):
        (a,) = DP.decide(_inputs(set()))
        self.assertIn("is gone", a.reason)
        self.assertFalse(a.reason.startswith(DP.RETIRED))

    def test_a_retired_ticket_whose_pane_is_still_live_is_left_alone(self):
        self.assertEqual(DP.decide(_inputs({"T-5"}, live={"%3"})), [])


class ExecuteRequeue(Base):
    def requeue(self, reason="its chat (dev-1) is gone"):
        DP.execute(self.root, self.cfg.tree(), self.state, [DP.Action("requeue", self.tid, "developer", reason=reason)],
                   log=lambda s: None)
        return self.board.get(self.tid)

    def test_a_ticket_the_worker_already_finished_keeps_its_status(self):
        for status in ("review", "done", "parked", "blocked"):
            with self.subTest(status=status):
                self.board.update(self.tid, status=status, by="dev-1", note=f"set {status}")
                before = self.board.get(self.tid)
                after = self.requeue()
                self.assertEqual(after["status"], status)
                self.assertEqual(len(after["notes"]), len(before["notes"]))
                self.board.update(self.tid, status="in-progress", by="dev-1", note="back")

    def test_a_retired_requeue_is_not_a_failed_start(self):
        t = self.requeue(f"{DP.RETIRED}: its chat (dev-1) ran `ak retire`")
        self.assertEqual(t["status"], "triaged")
        self.assertEqual(DP.restarts(t)[0], 0)
        self.assertIn("not a failed start", t["notes"][-1]["text"])

    def test_retiring_again_and_again_never_blocks_the_ticket(self):
        n = DP.max_restarts(self.cfg.tree())
        for i in range(n + 2):
            if i:
                self.board.claim(self.tid, "dev-1", pane="%7")    # the ticket starts again each time
            t = self.requeue(f"{DP.RETIRED}: its chat (dev-1) ran `ak retire`")
        self.assertEqual(t["status"], "triaged")
        self.assertEqual(DP.restarts(t)[0], 0)

    def test_a_real_death_is_still_counted(self):
        t = self.requeue()
        self.assertEqual(DP.restarts(t)[0], 1)


class RetiredBySelf(Base):
    def log(self, **kw):
        L.note_pane_end(self.state, "chat_stopped", pid="4242", by="ak retire", **kw)

    def test_an_own_retire_since_the_claim_counts(self):
        self.log(ticket=self.tid, own="1")
        self.assertEqual(L.retired_by_self(self.state, [self.board.get(self.tid)]), {self.tid})

    def test_a_retire_right_after_the_claim_is_not_older_than_it(self):
        with mock.patch.object(L.time, "time", lambda: 1_800_000_000.0):
            self.log(ticket=self.tid, own="1")
        ev = json.loads((self.state / "logs" / L.PANE_LOG).read_text())
        self.assertEqual(L._dt.datetime.strptime(ev["ts"], "%Y-%m-%dT%H:%M:%S%z").timestamp(), 1_800_000_000)

    def test_a_stop_from_outside_does_not(self):
        self.log(ticket=self.tid, why="retired from outside: plugin x")      # no `own`
        self.assertEqual(L.retired_by_self(self.state, [self.board.get(self.tid)]), set())

    def test_another_tickets_retire_does_not(self):
        self.log(ticket="T-other", own="1")
        self.assertEqual(L.retired_by_self(self.state, [self.board.get(self.tid)]), set())

    def test_a_retire_from_an_earlier_claim_does_not(self):
        f = self.state / "logs" / L.PANE_LOG
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps({"ts": "2000-01-01T00:00:00+0000", "kind": "chat_stopped", "ticket": self.tid,
                                 "own": "1"}) + "\n")
        self.assertEqual(L.retired_by_self(self.state, [self.board.get(self.tid)]), set())

    def test_no_log_is_no_retires(self):
        self.assertEqual(L.retired_by_self(self.state, [self.board.get(self.tid)]), set())

    def test_the_ticket_comes_from_the_chats_own_environment(self):
        with mock.patch.object(L.Path, "read_bytes", side_effect=OSError), \
                mock.patch.dict(os.environ, {"AGENTRYKIT_TICKET": "T-77"}):
            self.assertEqual(L._pid_ticket(1), "T-77")


class RetireFinishLogsTicket(Base):
    def finish(self, why):
        a = mock.Mock(finish="4242", delay=0, oneshot=True, why=why)
        with mock.patch.object(L, "_cmdline", return_value="claude --resume"), \
                mock.patch.object(L, "_pid_ticket", return_value=self.tid), \
                mock.patch.object(L.os, "kill"), mock.patch.object(L, "_cmd_dispatch_after", create=True), \
                mock.patch.object(L.time, "sleep"), mock.patch("agentrykit.dispatch.main", return_value=0, create=True):
            try:
                L._cmd_retire(a)
            except Exception:  # noqa: BLE001 - only the log line matters here
                pass
        f = self.state / "logs" / L.PANE_LOG
        return [json.loads(x) for x in f.read_text().splitlines() if "chat_stopped" in x][-1]

    def test_a_chats_own_retire_is_marked_own(self):
        ev = self.finish("")
        self.assertEqual((ev["ticket"], ev.get("own")), (self.tid, "1"))

    def test_a_retire_from_outside_is_not(self):
        ev = self.finish("retired from outside: plugin x")
        self.assertEqual((ev["ticket"], ev.get("own")), (self.tid, None))


class SquashShipped(Base):
    def commit(self, subject):
        util.run(["git", "-C", str(self.root), "-c", "user.email=a@example.invalid", "-c", "user.name=a",
                  "commit", "-q", "--allow-empty", "-m", subject], check=True)

    def shipped(self, *ids):
        tk = [{"id": i, "role": "developer", "status": "review"} for i in ids]
        return DP.shipped_reviews(self.root, self.cfg.tree(), tk)

    def test_a_squash_commit_on_main_counts_as_shipped(self):
        self.commit("Squash agentrykit/T-9 (next batch Z40; see ticket notes)")
        self.assertEqual(self.shipped("T-9", "T-8"), {"T-9"})

    def test_a_squash_of_another_ticket_or_a_similar_id_does_not(self):
        self.commit("Squash agentrykit/T-90 (next batch Z40)")
        self.assertEqual(self.shipped("T-9"), set())

    def test_a_plain_commit_that_mentions_the_branch_does_not(self):
        self.commit("fix: follow up on Squash agentrykit/T-9")
        self.assertEqual(self.shipped("T-9"), set())

    def test_no_git_history_is_not_an_error(self):
        with mock.patch.object(util, "run", side_effect=OSError("no git")):
            self.assertEqual(DP._squashed_branches(self.root, "main"), set())


if __name__ == "__main__":
    unittest.main()
