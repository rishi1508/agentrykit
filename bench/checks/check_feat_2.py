import contextlib, io, json, os, tempfile, unittest
from pathlib import Path
from tally.cli import main
from tally.report import over_budget
def run(*a):
    o = io.StringIO()
    with contextlib.redirect_stdout(o), contextlib.redirect_stderr(io.StringIO()):
        c = main(list(a))
    return c, o.getvalue()
class C(unittest.TestCase):
    def test_unit(self):
        self.assertEqual(over_budget({"food": -35000, "fun": -100, "rent": -5000}, {"food": 30000, "fun": 100, "rent": 9000}),
                         {"food": 5000})
    def test_cli(self):
        with tempfile.TemporaryDirectory() as t:
            os.environ["TALLY_HOME"] = t
            try:
                self.assertEqual(run("budget", "Food", "300")[0], 0)
                self.assertEqual(json.loads((Path(t) / "budgets.json").read_text()), {"food": 30000})
                self.assertIn("food", run("budget")[1])
                run("alias", "groceries", "food")
                run("add", "-200", "groceries", "--day", "2026-11-03")
                run("add", "-150", "food", "--day", "2026-11-04")
                c, out = run("report", "2026-11")
                self.assertIn("OVER food by 50.00", out)
            finally:
                os.environ.pop("TALLY_HOME", None)
