import argparse
import unittest
from agentrykit.cli import ONLY, build_parser, main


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

    def test_loading_one_command_gives_the_same_command(self):
        def pages(p):
            out = [(p.prog, p.format_help(), {k: getattr(v, "__qualname__", v) for k, v in p._defaults.items()})]
            for a in p._actions:
                if isinstance(a, argparse._SubParsersAction):
                    for n, q in a.choices.items():
                        out += [(n, *x) for x in pages(q)]
            return out
        whole = build_parser()._ak_sub.choices
        for c in ONLY:
            self.assertEqual(pages(build_parser(c)._ak_sub.choices[c]), pages(whole[c]), c)


if __name__ == "__main__":
    unittest.main()
