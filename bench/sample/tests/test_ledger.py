import datetime as dt
import tempfile
import unittest
from pathlib import Path

from tally import ledger

D = dt.date


class LedgerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "h"

    def tearDown(self):
        self.tmp.cleanup()

    def test_add_and_load(self):
        a = ledger.add_entry(self.home, D(2026, 11, 3), -1250, " Food ", "lunch", ["work"])
        b = ledger.add_entry(self.home, D(2026, 11, 4), 50000, "salary")
        self.assertEqual((a.id, b.id), (1, 2))
        got = ledger.load_entries(self.home)
        self.assertEqual([e.category for e in got], ["food", "salary"])
        self.assertEqual(got[0].tags, ["work"])

    def test_remove(self):
        ledger.add_entry(self.home, D(2026, 11, 3), -100, "food")
        self.assertTrue(ledger.remove_entry(self.home, 1))
        self.assertFalse(ledger.remove_entry(self.home, 1))
        self.assertEqual(ledger.load_entries(self.home), [])

    def test_between_middle_of_range(self):
        for d in (1, 10, 20):
            ledger.add_entry(self.home, D(2026, 11, d), -100, "food")
        got = ledger.between(ledger.load_entries(self.home), D(2026, 11, 1), D(2026, 11, 15))
        self.assertEqual([e.day.day for e in got], [1, 10])
