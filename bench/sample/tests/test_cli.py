import contextlib
import io
import os
import tempfile
import unittest

from tally.cli import main


def run(*argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = main(list(argv))
    return code, out.getvalue(), err.getvalue()


class CliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["TALLY_HOME"] = self.tmp.name

    def tearDown(self):
        os.environ.pop("TALLY_HOME", None)
        self.tmp.cleanup()

    def test_add_list_report(self):
        self.assertEqual(run("add", "-12.50", "food", "lunch", "--day", "2026-11-03")[0], 0)
        run("add", "1000", "salary", "--day", "2026-11-05")
        code, out, _ = run("list")
        self.assertIn("lunch", out)
        code, out, _ = run("report", "2026-11")
        self.assertEqual(code, 0)
        self.assertIn("spend -12.50", out)
        self.assertIn("net 987.50", out)

    def test_bad_amount(self):
        code, _, err = run("add", "abc", "food")
        self.assertEqual(code, 2)
        self.assertIn("bad amount", err)

    def test_rm_missing(self):
        self.assertEqual(run("rm", "9")[0], 1)
