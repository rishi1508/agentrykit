"""No browser-pairing check. A --wait-browser ticket starts like any other (browser work goes through Ardia);
only a dead web sign-in holds it (tests/test_signins.py)."""
import tempfile
import unittest
from pathlib import Path

from agentrykit import board as B
from agentrykit import dispatch as D
from test_dispatch import NOW, cfg, starts, ticket


class BrowserWaitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_starts_without_any_browser_record(self):
        acts = D.decide(D.Inputs([ticket(1, needs_browser=True), ticket(2)], [], [], cfg(), now=NOW))
        self.assertEqual(sorted(starts(acts)), ["T-1", "T-2"])

    def test_requeue_wait_browser_flags_the_ticket(self):
        board = B.Board(self.root / "state")
        t = board.add("developer", "needs a sign-in")
        board.claim(t["id"], "w")
        t = board.requeue(t["id"], "hub signed out", wait_browser=True)
        self.assertTrue(board.get(t["id"])["needs_browser"])
        self.assertEqual(t["status"], "triaged")


if __name__ == "__main__":
    unittest.main()
