"""Bare `ak` / `agentrykit` by folder (the launch rule): Home in ~, the project's cockpit in a set-up
project or any folder inside it (a linked worktree too), and in any other folder nothing starts: it says how to
set the folder up (and to `git init` first when it is not a repo)."""
import io
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from agentrykit import cli
from agentrykit import cockpit
from agentrykit import home as H


def _git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                        "GIT_COMMITTER_EMAIL": "t@t"})


class LaunchRule(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name).resolve()
        self.home = t / "home"
        self.proj = self.home / "acme"          # set up with init
        (self.proj / ".agentrykit").mkdir(parents=True)
        (self.proj / ".agentrykit" / "config.toml").write_text('[project]\nname = "acme"\n')
        (self.proj / "src" / "deep").mkdir(parents=True)
        _git("init", "-q", cwd=self.proj)
        _git("add", "-A", cwd=self.proj)
        _git("commit", "-qm", "init", cwd=self.proj)
        self.repo = self.home / "other-repo"     # a git repo never set up
        self.repo.mkdir()
        _git("init", "-q", cwd=self.repo)
        self.plain = self.home / "notes"          # not even git
        self.plain.mkdir()
        self.env = mock.patch.dict(os.environ, {"HOME": str(self.home), "GIT_CEILING_DIRECTORIES": str(t)})
        self.env.start()
        os.environ.pop("AGENTRYKIT_ROOT", None)
        self.cwd = os.getcwd()

    def tearDown(self):
        os.chdir(self.cwd)
        self.env.stop()
        self.tmp.cleanup()

    def bare(self, folder: Path, prog: str):
        """Run `<prog>` with no command in `folder`; returns (rc, printed, what opened, AGENTRYKIT_ROOT then)."""
        os.chdir(folder)
        opened = []
        out = io.StringIO()
        with mock.patch.object(H, "run_default", side_effect=lambda: opened.append("home") or 0), \
                mock.patch.object(cockpit, "_cmd", side_effect=lambda a: opened.append(("cockpit", a.action,
                                                                                      os.environ.get("AGENTRYKIT_ROOT"))) or 0), \
                mock.patch.object(sys, "argv", [f"/usr/local/bin/{prog}"]), \
                mock.patch.dict(os.environ, {}), redirect_stdout(out):
            rc = cli.main()
        return rc, out.getvalue(), opened

    def test_rule(self):
        for prog in ("ak", "agentrykit"):
            with self.subTest(prog=prog, where="home folder"):
                rc, out, opened = self.bare(self.home, prog)
                self.assertEqual((rc, opened), (0, ["home"]))
            for where, folder in (("set-up root", self.proj), ("its subfolder", self.proj / "src" / "deep")):
                with self.subTest(prog=prog, where=where):
                    rc, out, opened = self.bare(folder, prog)
                    self.assertEqual((rc, opened), (0, [("cockpit", "up", str(self.proj))]))
            with self.subTest(prog=prog, where="git repo not set up"):
                rc, out, opened = self.bare(self.repo, prog)
                self.assertEqual((rc, opened), (1, []))
                self.assertIn("isn't in AgentryKit yet", out)
                self.assertIn("  agentrykit init   ", out)
                self.assertIn("agentrykit init --yes", out)
                self.assertIn("commits it", out)                   # what init does
                self.assertIn(f"run `{prog}` from your home folder", out)
                self.assertNotIn("git init", out)
            with self.subTest(prog=prog, where="not a git repo"):
                rc, out, opened = self.bare(self.plain, prog)
                self.assertEqual((rc, opened), (1, []))
                self.assertIn("isn't a git repo", out)
                self.assertIn("  git init\n", out)
                self.assertIn("agentrykit init --yes", out)

    def test_linked_worktree_of_a_set_up_project_opens_its_cockpit(self):
        wt = self.home / "acme-wt"
        _git("worktree", "add", "-q", "-b", "wt", str(wt), cwd=self.proj)
        (wt / ".agentrykit" / "config.toml").unlink()      # an older worktree without the committed folder
        self.assertEqual(H.launch_rule(wt), ("project", self.proj))

    def test_home_folder_wins_even_when_it_is_a_repo(self):
        _git("init", "-q", cwd=self.home)
        self.assertEqual(H.launch_rule(self.home), ("home", None))
        self.assertEqual(H.launch_rule(self.plain), ("not-set-up", None))   # inside ~'s repo, never set up

    def test_ak_up_in_the_home_folder_opens_home_not_a_cockpit_for_home(self):
        from agentrykit import up as U
        os.chdir(self.home)
        with mock.patch.object(H, "_cmd", return_value=0) as home, mock.patch.object(U, "up") as team:
            self.assertEqual(cli.main(["up"]), 0)
        team.assert_not_called()
        self.assertEqual(home.call_args.args[0].action, "up")
        self.assertFalse(home.call_args.args[0].no_attach)

    def test_a_command_or_an_explicit_empty_argv_is_unchanged(self):
        os.chdir(self.plain)
        with mock.patch.object(H, "run_bare") as bare, redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main([]), 0)          # programmatic call: help, as before
        bare.assert_not_called()
        self.assertIn("ak <command> --help", out.getvalue())


if __name__ == "__main__":
    unittest.main()
