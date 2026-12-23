"""What broke running the docs' commands as written, from the packaged build."""
import argparse
import os
import unittest
from unittest import mock

from agentrykit import launch as L


def retire_args():
    return argparse.Namespace(finish="", delay=0.0, oneshot=False)


class RetireInsideOwnersTmuxTest(unittest.TestCase):
    """`ak do` / `ak up --headless` run from the person's own tmux pane: the worker inherits TMUX_PANE,
    and `ak retire` must still stop the worker instead of asking tmux about the person's pane."""

    def check(self, env: dict, target: str):
        with mock.patch.dict(os.environ, {"TMUX_PANE": "%3", **env}), \
                mock.patch.object(L, target, return_value=0) as want, \
                mock.patch.object(L, "tmux", side_effect=AssertionError("asked tmux")):
            self.assertEqual(L._cmd_retire(retire_args()), 0)
        want.assert_called_once()

    def test_ak_do_worker_retires_from_a_tmux_shell(self):
        self.check({"AGENTRYKIT_ONESHOT": "1"}, "_retire_oneshot")

    def test_headless_worker_retires_from_a_tmux_shell(self):
        os.environ.pop("AGENTRYKIT_ONESHOT", None)
        self.check({"AGENTRYKIT_HEADLESS": "1"}, "_retire_headless")


class RetireTrustsTheProcessNotTheFileTest(unittest.TestCase):
    """The pid file of an `ak do` / headless worker can outlive it; the pid may then be some other claude.
    Retire stops a process only if it was started for this ticket."""

    def fake_claude(self, ticket: str):
        import subprocess
        import sys
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "claude"],
                             env={**os.environ, "AGENTRYKIT_TICKET": ticket}, stdin=subprocess.DEVNULL)
        self.addCleanup(lambda: (p.kill(), p.wait()))
        return p

    def oneshot(self, pid: int) -> int:
        import tempfile
        from pathlib import Path
        state = Path(tempfile.mkdtemp())
        self.addCleanup(__import__("shutil").rmtree, state, True)
        (state / "oneshot").mkdir()
        (state / "oneshot" / "T-1.pid").write_text(str(pid))
        env = {"AGENTRYKIT_TICKET": "T-1", "AGENTRYKIT_STATE_DIR": str(state)}
        with mock.patch.dict(os.environ, env), mock.patch.object(L, "subprocess") as sp:   # not the module itself: without /proc, procfs runs ps
            code = L._retire_oneshot(1.0)
        self.assertEqual(sp.Popen.called, code == 0)
        return code

    def test_a_claude_of_another_ticket_is_not_stopped(self):
        self.assertEqual(self.oneshot(self.fake_claude("T-9").pid), 2)

    def test_the_tickets_own_claude_is_stopped(self):
        self.assertEqual(self.oneshot(self.fake_claude("T-1").pid), 0)


class QueuedWordingTest(unittest.TestCase):
    """`ak list` says "queued" for new and triaged; show, set, requeue and release said "[triaged]"."""

    def test_every_command_says_queued(self):
        import contextlib
        import io
        from agentrykit import cli
        from c_helpers import TempRepo
        repo = TempRepo()
        self.addCleanup(repo.cleanup)
        cwd = os.getcwd()
        os.chdir(repo.root)
        self.addCleanup(os.chdir, cwd)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.main(["add", "One"])
            cli.main(["show", "T-1"])
            cli.main(["set", "T-1", "--status", "triaged"])
            cli.main(["requeue", "T-1"])
            cli.main(["take", "T-1"])
            cli.main(["release", "T-1"])
        text = out.getvalue()
        self.assertNotIn("[new]", text)
        self.assertNotIn("[triaged]", text)
        self.assertGreaterEqual(text.count("[queued]"), 4, text)


class UpWithoutATerminalTest(unittest.TestCase):
    """`ak up` from a script or a chat (no terminal) printed tmux's "open terminal failed: not a terminal"."""

    def test_says_where_the_cockpit_runs(self):
        import argparse as ap
        import contextlib
        import io
        from agentrykit import board as B
        from agentrykit import cockpit as C
        out = io.StringIO()
        with mock.patch.object(B, "project_root", return_value="/x"), \
                mock.patch.object(B, "kit_config", return_value={}), \
                mock.patch.object(C, "up", return_value=["cockpit up"]), \
                mock.patch.object(L, "session_name", return_value="agentrykit-x"), \
                mock.patch.dict(os.environ, {"TMUX": ""}), \
                mock.patch("sys.stdin.isatty", return_value=False), \
                mock.patch("os.execvp", side_effect=AssertionError("attached")), \
                contextlib.redirect_stdout(out):
            rc = C._cmd(ap.Namespace(action="up", no_attach=False))
        self.assertEqual(rc, 0)
        self.assertIn("tmux -u attach -t =agentrykit-x", out.getvalue())


class DocsSayWhatTheBuildDoesTest(unittest.TestCase):
    def read(self, name):
        from pathlib import Path
        return (Path(__file__).resolve().parents[1] / name).read_text()

    def test_headless_logs_are_in_the_state_dir(self):
        self.assertNotIn(".agentrykit/state/logs", self.read("docs/QUICKSTART.md"))

    def test_every_ak_command_named_in_the_docs_exists(self):
        # README named `ak home tick unit`; the command is `ak home unit`
        import contextlib
        import io
        import re
        import shlex
        from agentrykit.cli import build_parser
        p = build_parser()
        for name in ("README.md", "docs/QUICKSTART.md", "docs/MULTI-PROJECT.md"):
            for cmd in re.findall(r"`ak ([a-z][^`<…]*)`", self.read(name)):
                err = io.StringIO()
                with self.subTest(doc=name, cmd=cmd), contextlib.redirect_stderr(err), \
                        contextlib.redirect_stdout(io.StringIO()):
                    try:
                        p.parse_args(shlex.split(cmd))
                    except (SystemExit, ValueError):
                        pass
                    self.assertNotIn("invalid choice", err.getvalue(), f"{name}: `ak {cmd}`")

    def test_readme_build_works_where_pip_is_externally_managed(self):
        # Debian/Ubuntu Python refuses `pip install build` (PEP 668); pipx is needed for the install anyway
        readme = self.read("README.md")
        self.assertNotIn("pip install build", readme)
        self.assertIn("pipx run build", readme)


class PackageInstallUpdateTest(unittest.TestCase):
    """A pipx install is not a clone: doctor and self-update say how it updates, not "reinstall from a clone"."""

    def test_describe_and_self_update_name_pipx(self):
        import tempfile
        from pathlib import Path
        from agentrykit import selfupdate as S
        with tempfile.TemporaryDirectory() as d:
            self.assertIn("pipx install --force", S.describe(Path(d)))
            with self.assertRaises(S.UpdateError) as e:
                S._state(Path(d))
            self.assertIn("pipx install --force", str(e.exception))


class HomeSessionIsFoundTest(unittest.TestCase):
    """`ak home down` said "Home is not running" with agentrykit-home open: has_session asked about the
    name a project called "home" would get (agentrykit-home-project)."""

    def test_has_session_asks_tmux_about_agentrykit_home(self):
        from agentrykit import home
        asked = []
        with mock.patch("shutil.which", return_value="/usr/bin/tmux"), \
                mock.patch.object(L, "_has", side_effect=lambda s: asked.append(s) or s == "agentrykit-home"):
            self.assertTrue(home.has_session())
        self.assertEqual(asked, ["agentrykit-home"])


class AkDoGateLitterTest(unittest.TestCase):
    """A Python repo with no .gitignore: the gate's __pycache__ made `ak do` keep a merged worktree and say
    "commit them there, then ak merge"."""

    def test_files_the_gate_made_do_not_keep_a_merged_worktree(self):
        from pathlib import Path
        from agentrykit import board as B
        from agentrykit import do as DO
        from agentrykit import merge
        from c_helpers import TempRepo, sh
        repo = TempRepo('[commands]\ngate = "mkdir -p cache && touch cache/x.pyc"\n[worktree]\ndir = "../wt"\n')
        self.addCleanup(repo.cleanup)

        def worker(argv, env, cwd, pidf):
            (Path(cwd) / "mul.txt").write_text("ok\n")
            sh("git add -A && git commit -qm work", cwd)
            return 0
        out: list[str] = []
        rc = DO.do(repo.root, "Add mul", worker=worker, ask=lambda q: True, show=lambda wt, m: None, log=out.append)
        self.assertEqual(rc, merge.OK, out)
        self.assertEqual(B.Board(repo.state).all()[-1]["status"], "done")
        self.assertEqual(len(sh("git worktree list", repo.root).splitlines()), 1, out)
        self.assertFalse(any("kept" in line for line in out), out)


if __name__ == "__main__":
    unittest.main()
