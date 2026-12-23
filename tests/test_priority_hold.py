"""A freed slot goes to the highest-priority queued ticket. A P1 blocked for a moment (waiting for a
web sign-in, or its previous chat still closing) keeps the slot from a P2 for dispatch.priority_hold_min
(a requeued P1 once lost the only slot to a P2, 13 s after its requeue)."""
import datetime as dt
import unittest

from agentrykit import dispatch as D
from test_dispatch import NOW, ACC, cfg, starts, ticket


def ago(minutes):
    return (NOW - dt.timedelta(minutes=minutes)).isoformat()


class PriorityHoldTest(unittest.TestCase):
    def _decide(self, queued, running=(), live=False, max_chats=1, **over):
        c = cfg(limits={"max_chats": max_chats}, roles={"developer": {"cap": 3}}, **over)
        return D.decide(D.Inputs(queued, [], list(running), c, now=NOW,
                                 signins_dead={} if live else {"hub": "signed out"}))   # the hold is the sign-in

    def _p1_waiting(self, minutes=0.2):
        return ticket(1318, pr="P1", created="2026-01-10T11:00:00+00:00", needs_browser=True,
                      needs_browser_at=ago(minutes), status="triaged")

    def test_p2_does_not_take_the_slot_of_a_p1_just_requeued_for_a_sign_in(self):
        acts = self._decide([self._p1_waiting(), ticket(327, pr="P2", created="2026-01-10T09:00:00+00:00")])
        self.assertEqual(starts(acts), [])
        skip = next(a for a in acts if a.ticket == "T-327")
        self.assertIn("keeps the slot free for T-1318", skip.reason)

    def test_the_p1_starts_once_the_sign_in_is_live(self):
        acts = self._decide([self._p1_waiting(), ticket(327, pr="P2")], live=True)
        self.assertEqual(starts(acts), ["T-1318"])

    def test_after_the_hold_the_p2_goes(self):
        acts = self._decide([self._p1_waiting(minutes=11), ticket(327, pr="P2")])
        self.assertEqual(starts(acts), ["T-327"])

    def test_a_spare_slot_still_goes_to_the_p2(self):
        acts = self._decide([self._p1_waiting(), ticket(327, pr="P2")], max_chats=2)
        self.assertEqual(starts(acts), ["T-327"])

    def test_hold_off_with_zero(self):
        acts = self._decide([self._p1_waiting(), ticket(327, pr="P2")], dispatch={"priority_hold_min": 0})
        self.assertEqual(starts(acts), ["T-327"])

    def test_same_priority_is_not_held(self):
        p1b = ticket(5, pr="P1", created="2026-01-10T11:30:00+00:00")
        self.assertEqual(starts(self._decide([self._p1_waiting(), p1b])), ["T-5"])

    def test_previous_chat_closing_holds_too(self):
        p1 = ticket(1318, pr="P1", status="triaged", updated=ago(0.5))
        running = [D.Running("T-1318", "developer", ACC)]
        acts = self._decide([p1, ticket(327, pr="P2")], running=running, max_chats=2)
        self.assertEqual(starts(acts), [])


if __name__ == "__main__":
    unittest.main()
