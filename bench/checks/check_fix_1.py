import datetime as dt, tempfile, unittest
from pathlib import Path
from tally import ledger
D = dt.date
class C(unittest.TestCase):
    def test_inclusive(self):
        with tempfile.TemporaryDirectory() as t:
            h = Path(t)
            for d in (1, 15, 30):
                ledger.add_entry(h, D(2026, 11, d), -100, "food")
            ledger.add_entry(h, D(2026, 12, 1), -100, "food")
            got = ledger.between(ledger.load_entries(h), D(2026, 11, 1), D(2026, 11, 30))
            self.assertEqual([e.day.day for e in got], [1, 15, 30])
            self.assertEqual(len(ledger.between(ledger.load_entries(h), D(2026, 11, 30), D(2026, 11, 30))), 1)
