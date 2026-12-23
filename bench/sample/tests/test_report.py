import datetime as dt
import unittest

from tally.models import Entry
from tally.report import month_bounds, monthly_summary

D = dt.date


class ReportTest(unittest.TestCase):
    def test_month_bounds(self):
        self.assertEqual(month_bounds(2026, 2), (D(2026, 2, 1), D(2026, 2, 28)))
        self.assertEqual(month_bounds(2026, 12), (D(2026, 12, 1), D(2026, 12, 31)))

    def test_summary_with_aliases(self):
        es = [Entry(1, D(2026, 11, 2), -500, "groceries"), Entry(2, D(2026, 11, 3), -300, "food"),
              Entry(3, D(2026, 11, 5), 10000, "salary")]
        s = monthly_summary(es, {"groceries": "food"})
        self.assertEqual(s["spend"], -800)
        self.assertEqual(s["income"], 10000)
        self.assertEqual(s["net"], 9200)
        self.assertEqual(s["by_category"], {"food": -800})
