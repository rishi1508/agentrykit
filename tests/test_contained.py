"""The *contained* tier is the no-sudo default.

Claude Code's OS sandbox is on wherever it really works (`launch.sandbox = auto`). A chat's shell cannot read
the owner's `_owner/` and `_home/` or the usual credential files. Its Edit/Write/Read tools get the same
paths as deny rules. It cannot write the repo's shared git dir: from a linked worktree it may write only that
worktree's own git admin dir, the object store and its ticket branch's ref and log. From the main checkout it
may not write the git dir at all.
"""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import board as B
from agentrykit import config as C
from agentrykit import contained as K
from agentrykit import doctor as Dr
from agentrykit import launch as L
from agentrykit import util


def cfg(**over):
    d = C.default_tree()
    d["project"]["name"] = "acme-app"
    return B.normalise(B._merge(d, over))


def git(*a, cwd):
    return subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def under(path: str, roots: list[str]) -> bool:
    return any(path == r or path.startswith(r.rstrip(os.sep) + os.sep) for r in roots)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name).resolve()
        self.root, self.state, self.home = t / "acme", t / "state", t / "home"
        self.root.mkdir()
        self.home.mkdir()
        self.env = mock.patch.dict(os.environ, {"AGENTRYKIT_STATE_DIR": str(self.state), "HOME": str(self.home),
                                                "XDG_STATE_HOME": str(t / "xdg")})
        self.env.start()
        self.avail = mock.patch.object(K, "unavailable", return_value=None)
        self.avail.start()

    def tearDown(self):
        self.avail.stop()
        self.env.stop()
        self.tmp.cleanup()

    def repo(self):
        git("init", "-q", "-b", "main", cwd=self.root)
        git("-c", "user.email=a@b", "-c", "user.name=a", "commit", "-q", "--allow-empty", "-m", "init", cwd=self.root)

    def worktree(self, ticket="T-7"):
        self.repo()
        wt = self.root.parent / "wt"
        git("worktree", "add", "-q", "-b", f"agentrykit/{ticket}", str(wt), cwd=self.root)
        return wt

    def box(self, cwd=None, **launch):
        return L.sandbox_settings(cfg(launch=launch) if launch else cfg(), self.state, cwd or self.root)


class DefaultTest(Base):
    def test_on_by_default_where_the_sandbox_works(self):
        self.assertEqual(C.default_tree()["launch"]["sandbox"], "auto")
        box = self.box()["sandbox"]
        self.assertTrue(box["enabled"] and box["failIfUnavailable"])
        self.assertFalse(box["allowUnsandboxedCommands"])

    def test_auto_without_a_working_sandbox_is_guard_only(self):
        with mock.patch.object(K, "unavailable", return_value="bwrap cannot make a user namespace"):
            self.assertIsNone(self.box())
            self.assertEqual(K.tier(cfg()), "guard only")
            # forced on: the chat refuses to start rather than run unconfined
            self.assertTrue(self.box(sandbox="worktree")["sandbox"]["failIfUnavailable"])
        self.assertEqual(K.tier(cfg()), "contained")
        self.assertIsNone(self.box(sandbox="off"))
        self.assertEqual(K.tier(cfg(launch={"sandbox": "off"})), "guard only")

    def test_probe_runs_bwrap_not_just_which(self):
        with mock.patch("sys.platform", "linux"), mock.patch("shutil.which", return_value="/usr/bin/x"), \
                mock.patch.object(K.subprocess, "run",
                                  return_value=subprocess.CompletedProcess([], 1, "", "setting up uid map: Permission denied")) as run:
            self.assertIn("uid map", K.probe())
        self.assertEqual(run.call_args[0][0][0], "bwrap")
        self.assertIn("--unshare-net", run.call_args[0][0])
        with mock.patch("sys.platform", "linux"), mock.patch("shutil.which", return_value=None):
            self.assertIn("bwrap", K.probe())
        with mock.patch("sys.platform", "linux"), mock.patch("shutil.which", return_value="/usr/bin/x"), \
                mock.patch.object(K.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")):
            self.assertIsNone(K.probe())

    def test_human_only_choice(self):
        self.assertIn("auto", C.SCHEMA["launch.sandbox"].choices)


class DenyReadTest(Base):
    def test_owner_home_and_credentials_unreadable_by_bash_and_tools(self):
        box = self.box()
        deny = box["sandbox"]["filesystem"]["denyRead"]
        xdg = Path(os.environ["XDG_STATE_HOME"]) / "agentrykit"
        for p in (xdg / "_owner", xdg / "_home", self.home / ".ssh", self.home / ".aws",
                  self.home / ".config" / "gh", self.home / ".git-credentials", self.home / ".netrc",
                  self.home / ".gnupg"):
            self.assertIn(str(p), deny)
        rules = box["permissions"]["deny"]
        self.assertIn(f"Read(/{xdg / '_owner'}/**)", rules)
        self.assertIn(f"Edit(/{xdg / '_owner'}/**)", rules)
        self.assertIn(f"Read(/{self.home / '.ssh'}/**)", rules)
        self.assertIn(f"Read(/{self.home / '.git-credentials'})", rules)

    def test_the_claude_login_is_unreadable(self):
        acct = self.home / ".claude-x"
        box = L.sandbox_settings(cfg(), self.state, self.root, account=str(acct))
        self.assertIn(str(acct / ".credentials.json"), box["sandbox"]["filesystem"]["denyRead"])

    def test_owner_dirs_never_writable(self):
        w = self.box()["sandbox"]["filesystem"]["allowWrite"]
        xdg = str(Path(os.environ["XDG_STATE_HOME"]) / "agentrykit")
        self.assertFalse(any(p.startswith(xdg + "/_") for p in w), w)
        self.assertIn(str(self.state), w)        # `ak board` until akd takes board writes (ticket 7)


class GitDirTest(Base):
    def test_main_checkout_gets_no_git_write(self):
        self.repo()
        fs = self.box()["sandbox"]["filesystem"]
        self.assertFalse(any(under(p, [str(self.root / ".git")]) for p in fs["allowWrite"]), fs)
        self.assertEqual(fs["denyWrite"], [str(self.root / ".git")])   # cwd is writable; its .git is not

    def test_worktree_writes_only_its_own_pieces(self):
        wt = self.worktree()
        common = self.root / ".git"
        w = self.box(cwd=wt)["sandbox"]["filesystem"]["allowWrite"]
        gw = [p for p in w if under(p, [str(common)])]
        self.assertEqual(sorted(gw), sorted([str(common / "worktrees" / "wt"), str(common / "objects"),
                                             str(common / "refs" / "heads" / "agentrykit"),
                                             str(common / "logs" / "refs" / "heads" / "agentrykit")]))
        self.assertNotIn(str(common), w)

    def test_a_commit_and_rebase_in_the_worktree_touch_only_allowed_paths(self):
        """The real check that the narrow set is enough: a commit and a rebase from the worktree change
        nothing in the shared git dir outside allowWrite (and main's ref not at all)."""
        wt = self.worktree()
        common = self.root / ".git"
        allowed = [p for p in self.box(cwd=wt)["sandbox"]["filesystem"]["allowWrite"]]
        for k, v in (("maintenance.auto", "false"), ("gc.auto", "0")):   # git's own background work comes and goes
            git("config", k, v, cwd=self.root)

        def snap():
            out = {}
            for d, _, fs in os.walk(common):
                for f in fs:
                    p = os.path.join(d, f)
                    st = os.stat(p)
                    out[p] = (st.st_mtime_ns, st.st_size, st.st_ino)
            return out
        before = snap()
        (wt / "a.txt").write_text("x")
        git("add", "a.txt", cwd=wt)
        git("-c", "user.email=a@b", "-c", "user.name=a", "commit", "-q", "-m", "a", cwd=wt)
        git("-c", "user.email=a@b", "-c", "user.name=a", "rebase", "-q", "main", cwd=wt)
        after = snap()
        changed = [p for p in after if before.get(p) != after[p]] + [p for p in before if p not in after]
        self.assertTrue(changed)
        self.assertEqual([p for p in changed if not under(p, allowed)], [])
        main_ref = str(common / "refs" / "heads" / "main")
        self.assertFalse(under(main_ref, allowed))

    def test_a_ticket_clone_owns_its_git_dir(self):
        """The switch point for ticket 6: a separate clone (not a linked worktree, not the main checkout)
        may write its own .git whole."""
        self.repo()
        clone = self.root.parent / "clone"
        git("clone", "-q", "--shared", str(self.root), str(clone), cwd=self.root.parent)
        self.assertEqual(K.git_write_paths(clone, self.root), ([str(clone / ".git")], []))
        self.assertEqual(K.git_write_paths(self.root, self.root), ([], [str(self.root / ".git")]))


class LaunchTest(Base):
    def test_build_command_carries_the_account_deny(self):
        self.repo()
        c = cfg(claude={"config_dir": str(self.home / ".claude-x")})
        c["roles"] = {"developer": {"model": "opus"}}
        with mock.patch.object(L, "write_agent", return_value="a"), \
                mock.patch.object(L, "write_mcp", return_value=Path("/x")):
            argv, _ = L.build_command(self.root, c, self.state, "developer", account=str(self.home / ".claude-x"))
        s = json.loads(argv[argv.index("--settings") + 1])
        self.assertIn(str(self.home / ".claude-x" / ".credentials.json"), s["sandbox"]["filesystem"]["denyRead"])


class DoctorTest(Base):
    def check(self, sandbox="auto"):
        out = []
        fake = mock.MagicMock()
        fake.cfg.get.side_effect = lambda k, default=None: {"launch.sandbox": sandbox}.get(k, default)
        fake.add.side_effect = lambda status, name, detail, fix="": out.append((status, name, detail))
        Dr.Doctor.check_sandbox(fake)
        return out

    def test_doctor_names_the_tier(self):
        lvl, _, msg = self.check()[0]
        self.assertEqual(lvl, "ok")
        self.assertTrue(msg.startswith("contained"), msg)
        with mock.patch.object(K, "unavailable", return_value="bwrap: setting up uid map: Permission denied"):
            lvl, _, msg = self.check()[0]
            self.assertEqual(lvl, "warn")
            self.assertTrue(msg.startswith("guard only"), msg)
            self.assertIn("uid map", msg)
            lvl, _, msg = self.check(sandbox="worktree")[0]
            self.assertEqual(lvl, "fail")
        lvl, _, msg = self.check(sandbox="off")[0]
        self.assertEqual(lvl, "warn")
        self.assertTrue(msg.startswith("guard only"), msg)


if __name__ == "__main__":
    unittest.main()
