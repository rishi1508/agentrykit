import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path

from agentrykit import guard as G
from agentrykit import init_wizard as W
from agentrykit import uninstall as U
from agentrykit import util
from agentrykit.cli import main
from agentrykit.detect import Found

MACHINE = {"system.os": Found("linux", "t"), "system.cores": Found(8, "t"), "system.ram_gb": Found(32.0, "t"),
           "tools.tmux": Found("tmux 3.4", "t"), "tools.claude": Found("1.0", "t"), "tools.git": Found("git", "t")}


class UninstallTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.root = self.d / "acme-app"
        util.run(["git", "init", "-q", "-b", "main", str(self.root)], check=True)
        util.run(["git", "-C", str(self.root), "-c", "user.email=a@example.invalid", "-c", "user.name=a",
                  "commit", "-q", "--allow-empty", "-m", "x"], check=True)
        self.state = self.d / "state"
        self.env = {"AGENTRYKIT_STATE_DIR": str(self.state), "AGENTRYKIT_PROFILE": str(self.d / "profile.toml")}
        os.environ.update(self.env)
        W.run_init(self.root, interactive=False, out=lambda s: None, machine=MACHINE, home=self.d,
                   flags={"set": W.parse_sets(["commands.gate=true"]), "no_verify": True, "no_commit": True})
        G.install(self.root)
        self.wt = self.d / "wt"
        util.run(["git", "-C", str(self.root), "worktree", "add", "-q", "-b", "w", str(self.wt)], check=True)
        for base in (self.root, self.wt):
            (base / ".claude" / "agents").mkdir(parents=True, exist_ok=True)
            (base / ".claude" / "agents" / "agentrykit-developer.md").write_text("x")
            (base / ".claude" / "agents" / "mine.md").write_text("keep")
        self.exclude = self.root / ".git" / "info" / "exclude"
        self.exclude.write_text(self.exclude.read_text() + ".claude/agents/agentrykit-*.md\nbuild/\n")

    def tearDown(self):
        for k in self.env:
            os.environ.pop(k, None)
        self.tmp.cleanup()

    def un(self, **kw):
        lines = []
        rc = U.run_uninstall(self.root, out=lines.append, stop_procs=False, **kw)
        return rc, "\n".join(lines)

    def test_default_keeps_config_and_state(self):
        self.assertTrue(G.installed(self.root))
        self.assertEqual(len(U.agent_files(self.root)), 2)
        rc, text = self.un()
        self.assertEqual(rc, 0, text)
        self.assertFalse(G.installed(self.root))
        self.assertEqual(U.agent_files(self.root), [])
        self.assertTrue((self.wt / ".claude" / "agents" / "mine.md").is_file())
        ex = self.exclude.read_text().splitlines()
        self.assertNotIn(W.EXCLUDE_LINE, ex)
        self.assertNotIn(".claude/agents/agentrykit-*.md", ex)
        self.assertIn("build/", ex)
        self.assertTrue(util.kit_dir(self.root).is_dir())
        self.assertTrue(self.state.is_dir())
        self.assertIn("--purge", text)
        self.assertEqual(self.un(), (0, "nothing to remove\nkept .agentrykit/ and the board; `ak uninstall --purge` "
                                        "deletes them, `ak init` restores the rest"))

    def test_purge_lists_then_asks(self):
        rc, text = self.un(purge=True, interactive=False)
        self.assertEqual(rc, 1)
        self.assertIn("--yes", text)
        self.assertIn(str(util.kit_dir(self.root)), text)
        self.assertTrue(G.installed(self.root))            # nothing changed
        rc, _ = self.un(purge=True, interactive=True, inp=lambda q: "n")
        self.assertEqual(rc, 1)
        self.assertTrue(util.kit_dir(self.root).is_dir())
        rc, text = self.un(purge=True, interactive=True, inp=lambda q: "y")
        self.assertEqual(rc, 0, text)
        self.assertFalse(util.kit_dir(self.root).exists())
        self.assertFalse(self.state.exists())
        self.assertFalse(G.installed(self.root))

    def test_purge_leaves_nothing(self):
        import json
        from unittest import mock
        from agentrykit import launch as L
        from agentrykit import watcher as Wt
        git = lambda *a: util.run(["git", "-C", str(self.root), *a], check=True)  # noqa: E731
        base = self.d / "acme-app-wt"
        git("worktree", "add", "-q", "-b", "agentrykit/T-1", str(base / "T-1"))
        (base / "T-1" / "done.txt").write_text("x")
        util.run(["git", "-C", str(base / "T-1"), "add", "done.txt"], check=True)
        util.run(["git", "-C", str(base / "T-1"), "-c", "user.email=a@example.invalid", "-c", "user.name=a",
                  "commit", "-q", "-m", "t1"], check=True)
        git("branch", "agentrykit/T-2", "agentrykit/T-1")
        (base / "T-1" / "wip.txt").write_text("x")
        # the shared .claude/ holds only what we put there
        for f in (self.root / ".claude" / "agents" / "mine.md", self.wt / ".claude" / "agents" / "mine.md"):
            f.unlink()
        claude_json = self.d / "account" / ".claude.json"
        claude_json.parent.mkdir()
        claude_json.write_text(json.dumps({"projects": {"/elsewhere": {"hasTrustDialogAccepted": True}}}))
        env = {"CLAUDE_CONFIG_DIR": str(claude_json.parent), "HOME": str(self.d)}
        self.assertTrue(L.pretrust(self.root, env, record=self.state / "pretrusted.json"))
        xdg = self.d / "xdg"
        unit = Wt.write_unit(self.root, xdg / "systemd" / "user")
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg)}):
            rc, text = self.un(purge=True, interactive=False)
            self.assertEqual(rc, 1)
            for want in ("worktree", "HAS UNCOMMITTED CHANGES", "agentrykit/T-2", "NOT MERGED", "trust entry", unit.name):
                self.assertIn(want, text)
            self.assertTrue((base / "T-1").is_dir())                        # nothing changed yet
            rc, text = self.un(purge=True, yes=True, force=True)   # unsaved work goes only with --force
        self.assertEqual(rc, 0, text)
        self.assertFalse(base.exists())
        self.assertEqual(util.run(["git", "-C", str(self.root), "branch", "--list", "agentrykit/*"]).stdout.strip(), "")
        self.assertFalse(unit.exists())
        self.assertEqual(json.loads(claude_json.read_text()),
                         {"projects": {"/elsewhere": {"hasTrustDialogAccepted": True}}})
        for wt in (self.root, self.wt):
            self.assertFalse((wt / ".claude").exists(), wt)
        self.assertFalse(util.kit_dir(self.root).exists())
        self.assertFalse(self.state.exists())

    def test_tidy_keeps_user_claude_files(self):
        rc, _ = self.un(purge=True, yes=True)
        self.assertEqual(rc, 0)
        self.assertTrue((self.root / ".claude" / "agents" / "mine.md").is_file())

    def test_purge_yes_and_refuses_dangerous_state_dir(self):
        os.environ["AGENTRYKIT_STATE_DIR"] = str(self.d)          # contains the project
        rc, text = self.un(purge=True, yes=True)
        self.assertEqual(rc, 2)
        self.assertIn("refusing", text)
        self.assertTrue(util.kit_dir(self.root).is_dir())
        os.environ["AGENTRYKIT_STATE_DIR"] = str(self.state)
        self.assertEqual(self.un(purge=True, yes=True)[0], 0)
        self.assertFalse(util.kit_dir(self.root).exists())

    def test_uninstall_stops_the_watcher(self):
        from unittest import mock
        from agentrykit import watcher as Wt
        lines = []
        with mock.patch.object(Wt, "stop", return_value="stopped the watcher (pid 5)") as st:
            U.run_uninstall(self.root, out=lines.append)
        st.assert_called_once_with(self.root)
        self.assertIn("stopped the watcher (pid 5)", lines)
        lines = []
        with mock.patch.object(Wt, "stop", return_value="watcher not running"):
            U.run_uninstall(self.root, out=lines.append)
        self.assertFalse([x for x in lines if "watcher" in x])

    def test_cli(self):
        bare = self.d / "bare"
        bare.mkdir()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(["uninstall", "--dir", str(bare)]), 2)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(main(["uninstall", "--dir", str(self.root)]), 0)
        self.assertIn("guard hook", out.getvalue())


if __name__ == "__main__":
    unittest.main()
