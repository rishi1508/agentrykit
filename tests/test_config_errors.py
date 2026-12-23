"""One config-error path. A typo in config.toml is one message naming the file and line, never a traceback."""
import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path

from agentrykit import config as C
from agentrykit import doctor as D
from agentrykit import util
from agentrykit.cli import main

BAD = '[project]\nname = "acme"\n[limits]\nmax_chats = \n'


class ConfigErrorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "acme"
        util.run(["git", "init", "-q", "-b", "main", str(self.root)], check=True)
        util.run(["git", "-C", str(self.root), "-c", "user.email=a@b", "-c", "user.name=a",
                  "commit", "-q", "--allow-empty", "-m", "x"], check=True)
        (self.root / ".agentrykit").mkdir()
        self.path = self.root / ".agentrykit" / "config.toml"
        self.path.write_text(BAD)
        self.env = {"AGENTRYKIT_STATE_DIR": str(Path(self.tmp.name) / "state"),
                    "AGENTRYKIT_REGISTRY": str(Path(self.tmp.name) / "projects.toml")}
        os.environ.update(self.env)
        self.cwd = os.getcwd()
        os.chdir(self.root)

    def tearDown(self):
        os.chdir(self.cwd)
        for k in self.env:
            os.environ.pop(k, None)
        self.tmp.cleanup()

    def run_ak(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = main(list(argv))
        return rc, out.getvalue(), err.getvalue()

    def test_load_names_the_file_and_the_line(self):
        with self.assertRaises(C.ConfigError) as cm:
            C.load(self.root)
        e = cm.exception
        self.assertEqual(e.line, 4)
        self.assertEqual(e.path, self.path)
        self.assertIn(f"{self.path} line 4", str(e))
        self.assertIn("max_chats =", str(e))          # the offending line is quoted

    def test_commands_print_one_message_not_a_traceback(self):
        for argv in (["status"], ["up", "--no-attach"], ["dispatch"], ["attach", "T-1"], ["tokens"],
                     ["watch", "tick"]):
            with self.subTest(argv=argv):
                rc, out, err = self.run_ak(*argv)       # must not raise
                self.assertEqual(rc, 2, out + err)
                self.assertIn("config.toml line 4", err)
                self.assertNotIn("Traceback", out + err)

    def test_doctor_says_fix_the_line_not_ak_init(self):
        rc, out, _ = self.run_ak("doctor", "--dir", str(self.root))
        self.assertEqual(rc, 1)
        self.assertIn("config.toml line 4", out)
        row = [ln for ln in out.splitlines() if "fix:" in ln and "config" in ln.lower()]
        self.assertTrue(row, out)
        self.assertFalse(any("ak init" in ln for ln in row), row)
        self.assertTrue(any("line 4" in ln for ln in row), row)

    def test_a_wrong_type_is_one_line_too(self):                 # max_chats = "four"
        self.path.write_text('[project]\nname = "acme"\n\n[limits]\nmax_chats = "four"\n'
                             '[roles.developer]\ncap = 1\n')
        with self.assertRaises(C.ConfigError) as cm:
            C.load(self.root)
        e = cm.exception
        self.assertEqual((e.path, e.line), (self.path, 5))
        self.assertIn("limits.max_chats", str(e))
        self.assertIn("whole number", str(e))
        for argv in (["dispatch"], ["up", "--no-attach"], ["status"]):
            with self.subTest(argv=argv):
                rc, out, err = self.run_ak(*argv)
                self.assertEqual(rc, 2, out + err)
                self.assertIn("config.toml line 5", err)
                self.assertNotIn("Traceback", out + err)
        self.path.write_text('[project]\nname = "acme"\n[roles.developer]\ncap = "two"\n')
        with self.assertRaises(C.ConfigError) as cm:
            C.load(self.root)
        self.assertEqual(cm.exception.line, 4)
        self.assertIn("roles.developer.cap", str(cm.exception))

    def test_doctor_missing_config_still_says_init(self):
        self.path.unlink()
        checks = D.run_checks(self.root, None)
        cfg = [c for c in checks if c.name == "config"]
        self.assertTrue(any(c.fix == "ak init" for c in cfg))


if __name__ == "__main__":
    unittest.main()
