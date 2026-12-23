"""Uninstall never deletes unsaved work without --force, and leaves the machine as it found it (P2 lifecycle)."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import guard as G
from agentrykit import init_wizard as W
from agentrykit import registry as R
from agentrykit import uninstall as U
from agentrykit import util
from agentrykit.detect import Found

MACHINE = {"system.os": Found("linux", "t"), "system.cores": Found(8, "t"), "system.ram_gb": Found(32.0, "t"),
           "tools.tmux": Found("tmux 3.4", "t"), "tools.claude": Found("1.0", "t"), "tools.git": Found("git", "t")}
MINE = ('{\n    "permissions": {"allow": ["Bash(ls:*)"]},\n    "hooks": {"PreToolUse": [{"matcher": "Bash", '
        '"hooks": [{"type": "command", "command": "echo mine"}]}]}\n}\n')
WHO = ("-c", "user.email=a@example.invalid", "-c", "user.name=a")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.root = self.d / "acme-app"
        self.settings = G.settings_path(self.root)
        self.settings.parent.mkdir(parents=True)
        self.settings.write_text(MINE)
        util.run(["git", "init", "-q", "-b", "main", str(self.root)], check=True)
        self.git("add", "-A")
        self.git(*WHO, "commit", "-q", "-m", "x")
        self.env = mock.patch.dict(os.environ, {
            "XDG_STATE_HOME": str(self.d / "state"), "XDG_CONFIG_HOME": str(self.d / "config"),
            "AGENTRYKIT_PROFILE": str(self.d / "config" / "agentrykit" / "profile.toml"),
            "CLAUDE_CONFIG_DIR": str(self.d / "claude-home")})
        self.env.start()
        for k in ("AGENTRYKIT_STATE_DIR", "AGENTRYKIT_REGISTRY"):
            os.environ.pop(k, None)

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def git(self, *a, cwd=None):
        return util.run(["git", "-C", str(cwd or self.root), *a], check=True).stdout.strip()

    def init(self, **flags):
        out = []
        rc = W.run_init(self.root, interactive=False, out=out.append, machine=MACHINE, home=self.d,
                        flags={"set": W.parse_sets(["commands.gate=true"]), "no_verify": True, **flags})
        self.assertEqual(rc, 0, out)

    def un(self, **kw):
        lines = []
        rc = U.run_uninstall(self.root, out=lines.append, stop_procs=False, **kw)
        return rc, "\n".join(lines)


class UnsavedWorkTest(Base):
    def setUp(self):
        super().setUp()
        self.init(no_commit=True)
        self.base = self.d / "acme-app-wt"
        self.git("worktree", "add", "-q", "-b", "agentrykit/T-1", str(self.base / "T-1"))     # dirty
        (self.base / "T-1" / "wip.txt").write_text("half done")
        self.git("worktree", "add", "-q", "-b", "agentrykit/T-2", str(self.base / "T-2"))     # clean, unmerged
        (self.base / "T-2" / "done.txt").write_text("x")
        self.git("add", "done.txt", cwd=self.base / "T-2")
        self.git(*WHO, "commit", "-q", "-m", "t2", cwd=self.base / "T-2")
        self.git("worktree", "add", "-q", "-b", "agentrykit/T-3", str(self.base / "T-3"))     # clean, merged

    def branches(self):
        return self.git("branch", "--list", "agentrykit/*", "--format=%(refname:short)").split()

    def test_yes_alone_keeps_uncommitted_files_and_unmerged_branches(self):
        rc, text = self.un(purge=True, yes=True)
        self.assertEqual(rc, 0, text)
        self.assertEqual((self.base / "T-1" / "wip.txt").read_text(), "half done")
        self.assertEqual(sorted(self.branches()), ["agentrykit/T-1", "agentrykit/T-2"])
        self.assertFalse((self.base / "T-3").exists(), "a clean, merged worktree goes")
        self.assertFalse((self.base / "T-2").exists(), "a clean worktree goes; its commits stay on the branch")
        self.assertIn("uncommitted", text)
        self.assertIn("not merged", text)
        self.assertIn("--force", text)
        self.assertFalse(util.kit_dir(self.root).exists())

    def test_force_deletes_them(self):
        rc, text = self.un(purge=True, yes=True, force=True)
        self.assertEqual(rc, 0, text)
        self.assertFalse(self.base.exists())
        self.assertEqual(self.branches(), [])

    def test_the_list_says_what_stays(self):
        rc, text = self.un(purge=True, interactive=False)
        self.assertEqual(rc, 1)
        self.assertIn("kept unless --force", text)


class LeavesNothingTest(Base):
    def test_the_users_settings_file_comes_back_byte_for_byte(self):
        self.init(no_commit=True)
        G.install(self.root)
        self.assertTrue(G.installed(self.root))
        rc, text = self.un(purge=True, yes=True)
        self.assertEqual(rc, 0, text)
        self.assertEqual(self.settings.read_text(), MINE)

    def test_a_settings_file_edited_meanwhile_keeps_its_indent(self):
        self.init(no_commit=True)
        G.install(self.root)
        data = json.loads(self.settings.read_text())
        data["permissions"]["allow"].append("Bash(cat:*)")
        self.settings.write_text(json.dumps(data, indent=4) + "\n")
        self.un()
        self.assertFalse(G.installed(self.root))
        self.assertIn('\n    "permissions"', self.settings.read_text())
        self.assertIn("Bash(cat:*)", self.settings.read_text())

    def test_the_last_project_takes_the_registry_and_the_state_folder_with_it(self):
        self.init(no_commit=True)
        self.assertTrue(R.path().is_file())
        rc, text = self.un(purge=True, yes=True)
        self.assertEqual(rc, 0, text)
        left = sorted(p.relative_to(self.d).as_posix() for p in self.d.rglob("*")
                      if p.is_file() and not p.is_relative_to(self.root))
        self.assertEqual(left, ["config/agentrykit/profile.toml"], "only the profile stays, and uninstall says so")
        self.assertFalse((self.d / "state" / "agentrykit").exists())
        self.assertIn("ak profile reset", text)

    def test_a_registry_with_another_project_stays(self):
        self.init(no_commit=True)
        other = self.d / "other-app"
        util.run(["git", "init", "-q", "-b", "main", str(other)], check=True)
        (other / ".agentrykit").mkdir()
        (other / ".agentrykit" / "config.toml").write_text('[project]\nname = "other-app"\n')
        R.ensure(other)
        self.un(purge=True, yes=True)
        self.assertEqual([p.name for p in R.load()], ["other-app"])

    def test_nothing_of_ours_stays_staged(self):
        self.init(no_commit=True)
        self.git("add", "-A")                       # what init's own commit step stages
        rc, text = self.un(purge=True, yes=True)
        self.assertEqual(rc, 0, text)
        self.assertEqual(self.git("status", "--porcelain"), "", text)


if __name__ == "__main__":
    unittest.main()
