import contextlib, csv, io, os, tempfile, unittest
from pathlib import Path
from tally.cli import main
def run(*a):
    o = io.StringIO()
    with contextlib.redirect_stdout(o), contextlib.redirect_stderr(io.StringIO()):
        c = main(list(a))
    return c, o.getvalue()
class C(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.TemporaryDirectory(); os.environ["TALLY_HOME"] = self.t.name
        run("add", "-12.50", "food", 'lunch, "big"', "--day", "2026-11-03", "--tag", "work", "--tag", "x")
        run("add", "1000", "salary", "--day", "2026-11-02")
        run("add", "-1", "food", "--day", "2026-10-31")
    def tearDown(self):
        os.environ.pop("TALLY_HOME", None); self.t.cleanup()
    def test_stdout(self):
        c, out = run("export", "2026-11")
        self.assertEqual(c, 0)
        rows = list(csv.reader(io.StringIO(out)))
        self.assertEqual(rows[0], ["id", "day", "amount", "category", "note", "tags"])
        self.assertEqual(rows[1], ["2", "2026-11-02", "1000.00", "salary", "", ""])
        self.assertEqual(rows[2], ["1", "2026-11-03", "-12.50", "food", 'lunch, "big"', "work;x"])
        self.assertEqual(len(rows), 3)
    def test_out(self):
        p = Path(self.t.name) / "o.csv"
        c, out = run("export", "2026-11", "--out", str(p))
        self.assertEqual((c, out.strip()), (0, ""))
        self.assertEqual(len(list(csv.reader(p.open()))), 3)
