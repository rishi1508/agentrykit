import contextlib
import io
import os
import tempfile
import tomllib
import unittest
from pathlib import Path

from agentrykit import config as C
from agentrykit.cli import main

V1 = '''[project]
name = "acme-app"

[lead]
mode = "none"

[launch]
permissions = "acceptEdits"

[roles.developer]
gated = true
'''


def run_cli(*argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = main(list(argv))
    return rc, out.getvalue(), err.getvalue()


class ConfigMigrateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / ".agentrykit").mkdir()
        self.path = self.root / ".agentrykit" / "config.toml"
        os.environ["AGENTRYKIT_STATE_DIR"] = str(self.root / "state")
        self.old = os.getcwd()
        os.chdir(self.root)

    def tearDown(self):
        os.chdir(self.old)
        os.environ.pop("AGENTRYKIT_STATE_DIR", None)
        self.tmp.cleanup()

    def test_new_files_carry_the_current_version(self):
        C.save(self.root, C.default_tree())
        self.assertEqual(tomllib.loads(self.path.read_text())["kit"]["config_version"], C.CONFIG_VERSION)
        rc, out, _ = run_cli("config", "migrate")
        self.assertEqual(rc, 0)
        self.assertIn("already format", out)

    def test_v1_file_still_loads_and_validate_warns(self):
        self.path.write_text(V1)
        cfg = C.load(self.root)
        self.assertEqual(cfg.get("launch.permission_mode"), "acceptEdits")
        errors, warnings = C.validate(cfg)
        self.assertEqual(errors, [])
        self.assertTrue(any("ak config migrate" in w for w in warnings), warnings)

    def test_migrate_dry_run_writes_nothing(self):
        self.path.write_text(V1)
        rc, out, _ = run_cli("config", "migrate", "--dry-run")
        self.assertEqual(rc, 0)
        self.assertIn("renamed launch.permissions -> launch.permission_mode", out)
        self.assertIn("renamed roles.developer.gated -> roles.developer.merges", out)
        self.assertEqual(self.path.read_text(), V1)

    def test_migrate_writes_new_format_and_keeps_backup(self):
        self.path.write_text(V1)
        rc, out, _ = run_cli("config", "migrate")
        self.assertEqual(rc, 0, out)
        new = tomllib.loads(self.path.read_text())
        self.assertEqual(new["kit"]["config_version"], C.CONFIG_VERSION)
        self.assertEqual(new["launch"]["permission_mode"], "acceptEdits")
        self.assertNotIn("permissions", new["launch"])
        self.assertTrue(new["roles"]["developer"]["merges"])
        self.assertNotIn("gated", new["roles"]["developer"])
        self.assertEqual((self.root / ".agentrykit" / "config.toml.v1.bak").read_text(), V1)
        self.assertEqual(C.validate(C.load(self.root))[1], [])
        rc, out, _ = run_cli("config", "migrate")
        self.assertIn("already format", out)

    def test_both_names_keep_the_new_one(self):
        tree, v, changes = C.migrate_tree({"launch": {"permissions": "a", "permission_mode": "b"}})
        self.assertEqual((v, tree["launch"]), (1, {"permission_mode": "b"}))
        self.assertIn("dropped launch.permissions", changes[0])

    def test_newer_format_is_refused_with_self_update_hint(self):
        self.path.write_text(f"[kit]\nconfig_version = {C.CONFIG_VERSION + 1}\n")
        errors, _ = C.validate(C.load(self.root))
        self.assertTrue(any("ak self-update" in e for e in errors), errors)
        rc, _, err = run_cli("config", "migrate")
        self.assertNotEqual(rc, 0)
        self.assertIn("ak self-update", err)

    def test_one_migration_per_step(self):
        self.assertEqual(sorted(C.MIGRATIONS), list(range(2, C.CONFIG_VERSION + 1)))


if __name__ == "__main__":
    unittest.main()
