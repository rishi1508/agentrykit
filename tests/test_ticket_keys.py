"""per-project ticket keys (ACME-12, like Jira). Files and ids stay T-n; people see KEY-n."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import board as B
from agentrykit import inbox as I
from agentrykit import util


def _project(base: Path, folder: str, name: str, key: str = "") -> Path:
    root = base / folder
    root.mkdir()
    cfg = util.config_path(root)
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(f'[project]\nname = "{name}"\n' + (f'ticket_key = "{key}"\n' if key else ""))
    return root


class KeyParsingTest(unittest.TestCase):
    def test_derive_key(self):
        self.assertEqual(B.derive_key("acmecorp"), "ACMECORP")
        self.assertEqual(B.derive_key("acme-app"), "ACMEAPP")
        self.assertEqual(B.derive_key("2fast web"), "FASTWEB")
        self.assertEqual(B.derive_key("---"), "T")
        self.assertEqual(len(B.derive_key("a" * 40)), 16)

    def test_ticket_key_prefers_setting_and_ignores_a_bad_one(self):
        self.assertEqual(B.ticket_key({"project": {"name": "atlas", "ticket_key": "VY"}}), "VY")
        self.assertEqual(B.ticket_key({"project": {"name": "atlas", "ticket_key": "bad key"}}), "ATLAS")
        self.assertEqual(B.ticket_key({"project": {"name": "atlas"}}), "ATLAS")

    def test_norm_id_back_compat(self):
        for given in ("12", "T-12", "t-12", "ACME-12", "acme-12", " ACME-12 "):
            self.assertEqual(B.norm_id(given, "ACME"), "T-12", given)
        self.assertEqual(B.norm_id("OTHER-12"), "T-12")          # no project known: any key reads as its number
        with self.assertRaisesRegex(B.BoardError, "not a ticket of this project"):
            B.norm_id("OTHER-12", "ACME")

    def test_shown(self):
        self.assertEqual(B.shown("T-12", "ACME"), "ACME-12")
        self.assertEqual(B.shown("12", "ACME"), "ACME-12")
        self.assertEqual(B.shown("nonsense", "ACME"), "nonsense")


class BoardKeyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.b = B.Board(Path(self.tmp.name), key="ACME")

    def tearDown(self):
        self.tmp.cleanup()

    def test_files_keep_t_n_and_every_spelling_finds_the_ticket(self):
        t = self.b.add("developer", "one")
        self.assertEqual(t["id"], "T-1")
        self.assertTrue((Path(self.tmp.name) / "board" / "T-1.json").is_file())
        for given in ("1", "T-1", "ACME-1"):
            self.assertEqual(self.b.get(given)["title"], "one")
        with self.assertRaises(B.BoardError):
            self.b.get("OTHER-1")

    def test_errors_and_renders_show_the_key(self):
        with self.assertRaisesRegex(B.BoardError, "ACME-9"):
            self.b.get("9")
        t = self.b.add("developer", "one")
        self.assertIn("ACME-1", B.render_ticket(t, None, False, key="ACME"))
        self.assertIn("ACME-1", B.render_list([t], 100, key="ACME"))

    def test_inbox_marks_round_trip(self):
        box = I.Inbox(self.b)
        item = box.add("look at the login screen → ACME-4, T-5")
        self.assertEqual(I.marks_of(item["text"]), ["ACME-4", "T-5"])
        line = I.line_of(item, key="ACME")
        self.assertIn("look at the login screen → ACME-4, T-5", line)


class TwoProjectsTest(unittest.TestCase):
    """Done = two projects side by side show distinct keys (home line and the web list)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        env = {"XDG_STATE_HOME": str(base / "state"), "AGENTRYKIT_REGISTRY": str(base / "projects.toml")}
        self.env = mock.patch.dict(os.environ, env)
        self.env.start()
        for k in ("AGENTRYKIT_STATE_DIR", "AGENTRYKIT_ROOT", "TMUX"):
            os.environ.pop(k, None)
        self.a = _project(base, "acmecorp", "acmecorp")
        self.v = _project(base, "atlas", "atlas", key="ATLAS")
        B._KEY_CACHE.clear()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_keys_are_distinct_and_numbers_kept(self):
        self.assertEqual((B.key_of(self.a), B.key_of(self.v)), ("ACMECORP", "ATLAS"))
        ta = B.board_for(self.a).add("developer", "a ticket")
        tv = B.board_for(self.v).add("developer", "v ticket")
        self.assertEqual((ta["id"], tv["id"]), ("T-1", "T-1"))
        self.assertEqual(B.shown(ta["id"], B.board_for(self.a).key), "ACMECORP-1")
        self.assertEqual(B.shown(tv["id"], B.board_for(self.v).key), "ATLAS-1")
        with self.assertRaises(B.BoardError):
            B.board_for(self.a).get("ATLAS-1")

    def test_home_and_web_show_each_projects_key(self):
        from agentrykit import needs
        from agentrykit import registry as R
        from agentrykit import web
        for root, title in ((self.a, "hub question"), (self.v, "app question")):
            R.ensure(root)
            b = B.board_for(root)
            t = b.add("developer", title)
            b.update(t["id"], status="blocked", note="which one?", ask_owner=True)
        line = needs.machine(200)
        self.assertIn("ACMECORP-1", line)
        self.assertIn("ATLAS-1", line)
        rows = web.ticket_list({})["items"]
        self.assertEqual(sorted(r["label"] for r in rows), ["ACMECORP-1", "ATLAS-1"])
        self.assertTrue(all(r["ticket"] == "T-1" for r in rows))     # URLs and files keep T-n


class InitAsksTheKeyTest(unittest.TestCase):
    def test_key_check(self):
        from agentrykit import init_wizard as W
        self.assertIsNone(W._key_check("acme"))
        self.assertIsNotNone(W._key_check("1ACME"))
        self.assertIsNotNone(W._key_check("AC ME"))


if __name__ == "__main__":
    unittest.main()
