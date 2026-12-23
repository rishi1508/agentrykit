"""First-run honesty (P2 lifecycle): a failing gate is reported, not hidden (init stays instant and never commits);
`ak add` needs a project."""
import contextlib
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_init import Base, make_repo  # noqa: E402

from agentrykit import board as B  # noqa: E402
from agentrykit import init_wizard as W  # noqa: E402
from agentrykit import util  # noqa: E402
from agentrykit.cli import main  # noqa: E402

GATE = W.parse_sets(["commands.gate=make test"])


class FailingGateTest(Base):
    def log(self, root):
        return util.run(["git", "-C", str(root), "log", "--oneline"], check=True).stdout.strip().splitlines()

    def test_a_failing_gate_is_reported_with_its_log(self):
        root = make_repo(self.d / "acme-app")
        before = self.log(root)
        rc = self.init(root, yes=True, set=GATE, verify=self.fake_verify("fail"))
        self.assertEqual(rc, 0, self.out)
        self.assertEqual(self.log(root), before, "init never commits")
        self.assertIn("gate check fail", self.out)
        self.assertIn("/x/init-gate.log", self.out)
        self.assertTrue(util.config_path(root).is_file(), "the config stays, so the gate can be changed")
        self.assertEqual(W.gate_check(root, "make test")["status"], "fail")

    def test_a_gate_that_timed_out_is_recorded(self):
        root = make_repo(self.d / "acme-app")
        self.assertEqual(self.init(root, yes=True, set=GATE, verify=self.fake_verify("timeout")), 0, self.out)
        self.assertEqual(W.gate_check(root, "make test")["status"], "timeout")

    def test_the_next_init_checks_the_gate_again(self):
        root = make_repo(self.d / "acme-app")
        self.init(root, yes=True, set=GATE, verify=self.fake_verify("fail"))
        rc = self.init(root, yes=True, verify=self.fake_verify("pass"))
        self.assertEqual(rc, 0, self.out)
        self.assertEqual(self.verified, ["make test", "make test"], "a failed check is never taken as checked")
        self.assertEqual(W.gate_check(root, "make test")["status"], "pass")
        self.init(root, yes=True, verify=self.fake_verify("pass"))
        self.assertEqual(len(self.verified), 2, "a passed check is not run again")

    def test_a_dead_background_check_reads_as_stopped(self):
        root = make_repo(self.d / "acme-app")
        self.init(root, yes=True, set=GATE, no_verify=True)
        util.atomic_write(W.gate_check_file(root), '{"status": "running", "gate": "make test", "pid": 999999999}')
        self.assertEqual(W.gate_check(root, "make test")["status"], "stopped")
        self.assertEqual(W.gate_check(root, "other"), {})


class AddOutsideAProjectTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.d / "state")})
        self.env.start()
        for k in ("AGENTRYKIT_STATE_DIR", "AGENTRYKIT_ROOT"):
            os.environ.pop(k, None)
        self.here = os.getcwd()

    def tearDown(self):
        os.chdir(self.here)
        self.env.stop()
        self.tmp.cleanup()

    def ak(self, cwd, *argv):
        out = io.StringIO()
        os.chdir(cwd)
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            try:
                rc = main(list(argv))
            except SystemExit as e:
                rc = e.code
        return rc, out.getvalue()

    def test_add_in_a_plain_folder_is_refused(self):
        plain = self.d / "notes"
        plain.mkdir()
        for argv in (("add", "fix the login page"), ("board", "add", "--role", "developer", "--title", "x")):
            rc, text = self.ak(plain, *argv)
            self.assertNotEqual(rc, 0, text)
            self.assertIn("ak init", text)
        self.assertFalse((self.d / "state").exists(), "no board is made for a folder that is not a project")

    def test_add_in_a_repo_without_ak_is_refused(self):
        repo = make_repo(self.d / "acme-app")
        rc, text = self.ak(repo, "add", "fix the login page")
        self.assertNotEqual(rc, 0, text)
        self.assertIn("ak init", text)

    def test_add_in_a_project_works_from_a_subfolder(self):
        repo = make_repo(self.d / "acme-app")
        (repo / ".agentrykit").mkdir()
        (repo / ".agentrykit" / "config.toml").write_text('[project]\nname = "acme-app"\n')
        (repo / "src").mkdir()
        rc, text = self.ak(repo / "src", "add", "fix the login page")
        self.assertEqual(rc, 0, text)
        self.assertIn(B.shown("T-1", B.key_of(repo)), text)


if __name__ == "__main__":
    unittest.main()
