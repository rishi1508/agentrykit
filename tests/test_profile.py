import contextlib
import io
import os
import stat
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import config as C
from agentrykit import profile as P
from agentrykit import util
from agentrykit.cli import main


class ProfileTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {"AGENTRYKIT_PROFILE": str(self.d / "p" / "profile.toml"),
                                                "AGENTRYKIT_ROLES_DIR": str(self.d / "roles")})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_path(self):
        self.assertEqual(P.path(), self.d / "p" / "profile.toml")
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.d / "x")}):
            os.environ.pop("AGENTRYKIT_PROFILE")
            self.assertEqual(P.path(), self.d / "x" / "agentrykit" / "profile.toml")

    def test_round_trip_and_mode(self):
        self.assertEqual(P.load(), {})
        prof = {"project": {"owner": "Sam", "user_type": "solo"}, "models": {"default": "opus", "effort": "medium"},
                "approvals": {"push": True, "money": True}, "report": {"style": "plain"},
                "roles": {"enabled": ["lead", "developer", "reviewer"]}, "claude": {"config_dir": ""}}
        p = P.save(prof)
        self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)
        self.assertEqual(P.load(), prof)
        self.assertEqual(tomllib.loads(p.read_text())["roles"]["enabled"], ["lead", "developer", "reviewer"])

    def test_only_profile_keys_survive(self):
        tree = C.default_tree()
        tree["project"]["name"] = "acme-app"
        tree["commands"]["gate"] = "npm test"
        warn = []
        prof = P.from_tree(tree, warn)
        self.assertNotIn("name", prof["project"])
        self.assertNotIn("commands", prof)
        self.assertNotIn("limits", prof)
        self.assertEqual(prof["roles"], {"enabled": ["lead", "developer", "reviewer"]})
        self.assertEqual(prof["models"]["default"], "opus")
        self.assertIn("approvals", prof)
        self.assertTrue(any("commands.gate" in w for w in warn))
        bad = P.from_tree({"report": {"style": "loud"}, "budget": {"pace_target_pct": 70}}, warn)
        self.assertEqual(bad, {"budget": {"pace_target_pct": 70}})

    def test_set_get_unset_and_refusals(self):
        P.set_key("report.style", "short")
        P.set_key("roles.enabled", "lead,developer")
        P.set_key("approvals.push", "no")
        self.assertEqual((P.get("report.style"), P.get("roles.enabled"), P.get("approvals.push")),
                         ("short", ["lead", "developer"], False))
        with self.assertRaises(P.ProfileError):
            P.set_key("commands.gate", "make")
        with self.assertRaises(C.ConfigError):
            P.set_key("report.style", "loud")
        self.assertTrue(P.unset_key("report.style"))
        self.assertFalse(P.unset_key("report.style"))

    def test_the_addon_folder_is_the_profiles_alone(self):
        P.set_key("kit.addon", "~/my addon")
        self.assertEqual(P.get("kit.addon"), "~/my addon")
        self.assertNotIn("kit", P.apply({"project": {"name": "x"}}, P.load()))
        self.assertIsNone(C.field_for("kit.addon"))
        with self.assertRaises(C.ConfigError):
            P.set_key("kit.addon", "here/not/absolute")
        P.set_key("kit.addon", "")
        self.assertEqual(P.get("kit.addon"), "")

    def test_import_project_and_file(self):
        root = self.d / "acme"
        (root / ".agentrykit").mkdir(parents=True)
        tree = C.default_tree(("lead", "developer", "reviewer", "qa"))
        tree["report"]["style"] = "detailed"
        C.save(root, tree)
        got = P.import_project(root)
        self.assertEqual(got["report"]["style"], "detailed")
        self.assertEqual(got["roles"]["enabled"], ["lead", "developer", "reviewer", "qa"])
        f = self.d / "prefs.toml"
        f.write_text('[models]\neffort = "high"\n[project]\nname = "x"\n')
        self.assertEqual(P.import_file(f), {"models": {"effort": "high"}})
        shipped = Path(__file__).resolve().parent.parent / "agentrykit" / "templates" / "profiles"
        for t in shipped.glob("*.toml"):
            self.assertTrue(P.import_file(t), t)

    def test_unreadable_profile_is_ignored(self):
        P.path().parent.mkdir(parents=True)
        P.path().write_text("[project\n")
        warn = []
        self.assertEqual(P.load(warn), {})
        self.assertTrue(warn)

    def test_apply_picks_roles(self):
        tree = C.default_tree()
        tree["roles"]["developer"]["cap"] = 3
        out = P.apply(tree, {"roles": {"enabled": ["assistant", "developer"]}, "report": {"style": "short"}})
        self.assertEqual(list(out["roles"]), ["assistant", "developer"])
        self.assertEqual(out["roles"]["developer"]["cap"], 3)
        self.assertEqual(out["roles"]["assistant"]["kind"], "solo")
        self.assertEqual(out["report"]["style"], "short")

    def test_cli(self):
        def ak(*args):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                rc = main(["profile", *args])
            return rc, out.getvalue()
        self.assertIn("no profile yet", ak("show")[1])
        self.assertEqual(ak("set", "project.owner", "Sam")[0], 0)
        self.assertEqual(ak("get", "project.owner"), (0, "Sam\n"))
        self.assertEqual(ak("set", "project.name", "x")[0], 2)
        self.assertEqual(ak("path")[1].strip(), str(P.path()))
        f = self.d / "f.toml"
        f.write_text('[report]\nstyle = "short"\n')
        self.assertEqual(ak("import", "--from", str(f))[0], 0)
        self.assertEqual(P.get("report.style"), "short")
        self.assertEqual(P.get("project.owner"), "Sam")
        self.assertEqual(ak("reset")[0], 0)
        self.assertFalse(P.path().exists())

    def test_import_seeds_role_preferences(self):
        f = self.d / "prefs.toml"
        f.write_text('[models]\neffort = "medium"\n[role_preferences]\nall = ["Plain, short reports"]\n'
                     'lead = ["Plan in hours", "Ask only with a default"]\n')
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["profile", "import", "--from", str(f)]), 0)
        self.assertEqual(P.get("models.effort"), "medium")
        self.assertIn("- Plain, short reports", (self.d / "roles" / "_all.md").read_text())
        self.assertIn("- Ask only with a default", (self.d / "roles" / "lead.md").read_text())
        g = self.d / "only.toml"
        g.write_text('[role_preferences]\nqa = "screenshots in every report"\n')
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["profile", "import", "--from", str(g)]), 0)
        self.assertTrue((self.d / "roles" / "qa.md").is_file())


if __name__ == "__main__":
    unittest.main()
