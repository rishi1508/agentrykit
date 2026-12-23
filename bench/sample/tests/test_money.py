import unittest

from tally.money import format_amount, parse_amount


class MoneyTest(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(parse_amount("12.5"), 1250)
        self.assertEqual(parse_amount("-3"), -300)
        self.assertEqual(parse_amount("0.07"), 7)
        self.assertEqual(parse_amount(" 4.00 "), 400)

    def test_parse_rejects_junk(self):
        for bad in ("", "abc", "1.234", "1..2", "--1"):
            with self.assertRaises(ValueError, msg=bad):
                parse_amount(bad)

    def test_format(self):
        self.assertEqual(format_amount(1250), "12.50")
        self.assertEqual(format_amount(-7), "-0.07")
        self.assertEqual(format_amount(0), "0.00")
