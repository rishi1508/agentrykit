"""A queued P0 at the project's cap pauses the lowest-priority, most recently started worker (never a P0)
so the P0 starts within a minute; one at a time per P0 (one sat 8 min behind 8 P1/P2
chats until the lead paused two by hand)."""
import datetime as dt
import tempfile
import unittest
from pathlib import Path

from agentrykit import dispatch as D
from test_dispatch import NOW, ACC, cfg, starts, ticket


def worker(n, pr, started_min_ago, role="developer"):
    at = (NOW - dt.timedelta(minutes=started_min_ago)).isoformat()
    t = ticket(n, role=role, pr=pr, status="in-progress", claim={"at": at, "pane": f"%{n}"})
    return t, D.Running(t["id"], role, ACC, pane=f"%{n}")


def preempts(acts):
    return [a.ticket for a in acts if a.act == "preempt"]


class P0PreemptTest(unittest.TestCase):
    def _decide(self, queued, workers, max_chats=3, cap=5, preempting=None):
        c = cfg(limits={"max_chats": max_chats}, roles={"developer": {"cap": cap}, "qa": {"cap": cap}})
        return D.decide(D.Inputs(queued, [w[0] for w in workers], [w[1] for w in workers], c, now=NOW,
                                 preempting=dict(preempting or {})))

    def test_p0_at_the_cap_pauses_the_newest_lowest_priority_worker(self):
        ws = [worker(1, "P1", 5), worker(2, "P2", 30), worker(3, "P2", 10)]
        acts = self._decide([ticket(1320, pr="P0")], ws)
        self.assertEqual(preempts(acts), ["T-3"])
        self.assertEqual(starts(acts), [])
        self.assertIn("room for P0 T-1320", next(a for a in acts if a.act == "preempt").reason)

    def test_one_at_a_time_while_the_worker_closes(self):
        ws = [worker(1, "P1", 5), worker(2, "P2", 30), worker(3, "P2", 10)]
        acts = self._decide([ticket(1320, pr="P0")], ws, preempting={"T-3": "T-1320"})
        self.assertEqual(preempts(acts), [])
        self.assertIn("T-3 is checkpointing", next(a for a in acts if a.ticket == "T-1320").reason)

    def test_never_pauses_a_p0_and_never_for_a_p1(self):
        ws = [worker(1, "P0", 5), worker(2, "P0", 30)]
        self.assertEqual(preempts(self._decide([ticket(1320, pr="P0")], ws, max_chats=2)), [])
        ws = [worker(1, "P2", 5), worker(2, "P2", 30)]
        self.assertEqual(preempts(self._decide([ticket(9, pr="P1")], ws, max_chats=2)), [])

    def test_role_cap_pauses_a_worker_of_that_role(self):
        ws = [worker(1, "P2", 5, role="qa"), worker(2, "P1", 30), worker(3, "P2", 40)]
        acts = self._decide([ticket(1320, pr="P0")], ws, max_chats=10, cap=2)
        self.assertEqual(preempts(acts), ["T-3"])

    def test_free_slot_just_starts(self):
        ws = [worker(1, "P2", 5)]
        acts = self._decide([ticket(1320, pr="P0")], ws)
        self.assertEqual((preempts(acts), starts(acts)), ([], ["T-1320"]))

    def test_decide_does_not_change_its_input(self):
        ws = [worker(1, "P2", 5)]
        inp = D.Inputs([ticket(1320, pr="P0")], [ws[0][0]], [ws[0][1]],
                       cfg(limits={"max_chats": 1}), now=NOW)
        D.decide(inp)
        self.assertEqual(inp.preempting, {})

    def test_record_is_read_back_while_fresh_and_in_progress(self):
        with tempfile.TemporaryDirectory() as d:
            st = Path(d)
            D._note_preempt(st, "T-3", "T-1320")
            now = dt.datetime.now().astimezone()
            self.assertEqual(D._preempting(st, {"T-3"}, now), {"T-3": "T-1320"})
            self.assertEqual(D._preempting(st, set(), now), {})
            self.assertEqual(D._preempting(st, {"T-3"}, now + dt.timedelta(minutes=6)), {})


if __name__ == "__main__":
    unittest.main()


class ExecutePreemptTest(unittest.TestCase):
    def test_execute_closes_the_worker_notes_it_and_tells_the_assistant(self):
        from unittest import mock
        from agentrykit import board as B
        with tempfile.TemporaryDirectory() as d:
            st = Path(d)
            b = B.Board(st)
            t = b.add("developer", "work", priority="P2")
            act = D.Action("preempt", t["id"], "developer", ACC, pane="%7",
                           reason=f"room for P0 T-1320: {t['id']} (P2, ...) checkpoints")
            with mock.patch("agentrykit.launch.retire_pane") as rp, mock.patch("agentrykit.watchdogs.post") as post:
                D.execute(st, cfg(), st, [act], log=lambda *_: None)
            self.assertEqual(rp.call_args.args[1], "%7")
            self.assertIn("P0 T-1320", rp.call_args.args[2])
            self.assertIn("Paused " + t["id"], post.call_args.args[3])
            self.assertIn("paused for P0 T-1320", b.get(t["id"])["notes"][-1]["text"])
            self.assertIn(t["id"], D._preempting(st, {t["id"]}, dt.datetime.now().astimezone()))
