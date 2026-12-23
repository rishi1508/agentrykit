import argparse
import unittest
from agentrykit.cli import build_parser, main


class CliTest(unittest.TestCase):
    def test_help_runs_with_missing_modules(self):
        self.assertEqual(main([]), 0)
        self.assertIsNotNone(build_parser())

    def test_no_help_page_prints_the_suppress_marker(self):
        def pages(p):
            yield p.prog, p.format_help()
            for a in p._actions:
                if isinstance(a, argparse._SubParsersAction):
                    for q in set(a.choices.values()):
                        yield from pages(q)
        self.assertEqual([prog for prog, page in pages(build_parser()) if argparse.SUPPRESS in page], [])


if __name__ == "__main__":
    unittest.main()
