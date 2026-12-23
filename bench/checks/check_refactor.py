import datetime as dt, re, tempfile, unittest
from pathlib import Path
import tally
from tally import categories, ledger, store
SRC = Path(tally.__file__).parent
GOLD_E = '{\n "entries": [\n  {\n   "id": 1,\n   "day": "2026-11-03",\n   "amount": -100,\n   "category": "food",\n   "note": "a",\n   "tags": [\n    "t"\n   ]\n  }\n ]\n}'
GOLD_A = '{\n "b": "food",\n "groceries": "food"\n}'
class C(unittest.TestCase):
    def test_bytes(self):
        with tempfile.TemporaryDirectory() as t:
            h = Path(t) / "new"
            ledger.add_entry(h, dt.date(2026, 11, 3), -100, "food", "a", ["t"])
            categories.set_alias(h, "groceries", "food"); categories.set_alias(h, "b", "food")
            self.assertEqual((h / "entries.json").read_text(), GOLD_E)
            self.assertEqual((h / "aliases.json").read_text(), GOLD_A)
            self.assertEqual(sorted(p.name for p in h.iterdir()), ["aliases.json", "entries.json"])
    def test_store_api(self):
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "x" / "y.json"
            self.assertEqual(store.read_json(p, {"d": 1}), {"d": 1})
            store.write_json(p, {"a": 1})
            self.assertEqual(store.read_json(p, None), {"a": 1})
    def test_no_dupes(self):
        for f in ("ledger.py", "categories.py"):
            self.assertIsNone(re.search(r"json\.(dump|load)\b", (SRC / f).read_text()), f)
