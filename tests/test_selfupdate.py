"""`ak self-update` against a local bare repo (no network): a kit clone fast-forwards to its upstream."""
import contextlib
import io
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from agentrykit import selfupdate as SU
from agentrykit.cli import main


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True).stdout.strip()


def run_cli(*argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = main(list(argv))
    return rc, out.getvalue(), err.getvalue()


ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
       "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid", "GIT_CONFIG_NOSYSTEM": "1"}


class SelfUpdateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        self.saved = {k: os.environ.get(k) for k in (*ENV, "AGENTRYKIT_KIT_DIR", "HOME")}
        os.environ.update(ENV, HOME=str(t))
        self.bare, self.dev, self.kit = t / "upstream.git", t / "dev", t / "kit"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.bare)], check=True)
        subprocess.run(["git", "clone", "-q", str(self.bare), str(self.dev)], check=True, capture_output=True)
        self.commit(self.dev, "0.1.0")
        git(self.dev, "push", "-q", "origin", "HEAD:main")
        subprocess.run(["git", "clone", "-q", str(self.bare), str(self.kit)], check=True)
        os.environ["AGENTRYKIT_KIT_DIR"] = str(self.kit)
        self.cwd = os.getcwd()
        os.chdir(t)  # no project here: the post-update config check stays quiet

    def tearDown(self):
        os.chdir(self.cwd)
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def commit(self, repo, version):
        (repo / "agentrykit").mkdir(exist_ok=True)
        (repo / "agentrykit" / "__init__.py").write_text(f'__version__ = "{version}"\n')
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", f"v{version}")

    def publish(self, version):
        self.commit(self.dev, version)
        git(self.dev, "push", "-q", "origin", "HEAD:main")

    def test_up_to_date(self):
        rc, out, _ = run_cli("self-update")
        self.assertEqual(rc, 0)
        self.assertIn("already up to date (0.1.0", out)

    def test_check_then_update_fast_forwards(self):
        self.publish("0.2.0")
        self.publish("0.3.0")
        before = git(self.kit, "rev-parse", "HEAD")
        rc, out, _ = run_cli("self-update", "--check")
        self.assertEqual(rc, 0)
        self.assertIn("update waiting: 2 new commit(s) on origin/main", out)
        self.assertEqual(git(self.kit, "rev-parse", "HEAD"), before, "--check changes nothing")
        rc, out, _ = run_cli("self-update")
        self.assertEqual(rc, 0, out)
        self.assertIn("updated 0.1.0 -> 0.3.0", out)
        self.assertEqual(git(self.kit, "rev-parse", "HEAD"), git(self.dev, "rev-parse", "HEAD"))

    def test_local_edits_refuse(self):
        self.publish("0.2.0")
        (self.kit / "agentrykit" / "__init__.py").write_text('__version__ = "hacked"\n')
        rc, _, err = run_cli("self-update")
        self.assertEqual(rc, 1)
        self.assertIn("local edits", err)
        self.assertEqual(SU.file_version(self.kit), "hacked")

    def test_local_commits_refuse_no_merge(self):
        self.publish("0.2.0")
        self.commit(self.kit, "0.1.1-local")
        head = git(self.kit, "rev-parse", "HEAD")
        rc, _, err = run_cli("self-update")
        self.assertEqual(rc, 1)
        self.assertIn("only fast-forwards", err)
        self.assertEqual(git(self.kit, "rev-parse", "HEAD"), head)

    def test_no_upstream_and_not_a_checkout(self):
        git(self.kit, "branch", "--unset-upstream")
        rc, _, err = run_cli("self-update")
        self.assertEqual(rc, 1)
        self.assertIn("tracks no upstream", err)
        self.assertIn("no upstream set", SU.describe(self.kit))
        plain = Path(self.tmp.name) / "plain"
        plain.mkdir()
        os.environ["AGENTRYKIT_KIT_DIR"] = str(plain)
        rc, _, err = run_cli("self-update")
        self.assertEqual(rc, 1)
        self.assertIn("not a git checkout", err)

    def test_a_package_inside_another_repo_leaves_that_repo_alone(self):   # pipx in a git home
        self.publish("0.2.0")                     # self.kit is behind its upstream
        site = self.kit / "venv" / "lib" / "site-packages"
        (site / "agentrykit").mkdir(parents=True)
        (site / "agentrykit" / "__init__.py").write_text('__version__ = "0.1.0"\n')
        before = git(self.kit, "rev-parse", "HEAD")
        os.environ["AGENTRYKIT_KIT_DIR"] = str(site)
        for argv in (["self-update"], ["self-update", "--check"]):
            with self.subTest(argv=argv):
                rc, out, err = run_cli(*argv)
                self.assertEqual(rc, 1, out + err)
                self.assertIn("pipx", err)
        self.assertEqual(git(self.kit, "rev-parse", "HEAD"), before)
        self.assertIn("installed as a package", SU.describe(site))

    def test_fetches_only_its_own_remote(self):
        other = Path(self.tmp.name) / "other.git"
        subprocess.run(["git", "init", "-q", "--bare", str(other)], check=True)
        git(self.kit, "remote", "add", "other", str(other))
        os.rename(other, str(other) + ".gone")  # a fetch of `other` would now fail
        self.publish("0.2.0")
        rc, out, err = run_cli("self-update")
        self.assertEqual(rc, 0, err)
        self.assertIn("-> 0.2.0", out)

    def test_doctor_line_shows_version_and_upstream(self):
        self.assertRegex(SU.describe(self.kit), r"\(\w{7}, updates from origin/main\)")


if __name__ == "__main__":
    unittest.main()
