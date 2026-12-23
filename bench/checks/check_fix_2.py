import unittest
from tally.money import parse_amount
class C(unittest.TestCase):
    def test_ok(self):
        for s, v in [("1,234.50", 123450), ("12,00,000", 120000000), ("+20", 2000), ("-1,000", -100000),
                     ("1,000,000", 100000000), ("12.5", 1250), ("999", 99900)]:
            self.assertEqual(parse_amount(s), v, s)
    def test_bad(self):
        for s in ("1,2.3", ",5", "1,,000", "5,", "+-1", "1,234,5.00", "abc", "", "1.234"):
            with self.assertRaises(ValueError, msg=s):
                parse_amount(s)
