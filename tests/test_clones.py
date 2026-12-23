"""In the strict tier a ticket gets a clone made as ak-agent
from an agent mirror, and code moves between the owner's repo and the agent's only as bundles.

The two uids are faked: `ak-agent-entry repo <verb>` runs in this process (AK_SIDE=agent while it does), sudo is
not used. The boundary harness (row 13) runs the same verbs as a real second user."""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

import agentrykit
from agentrykit import agent_entry as E
from agentrykit import board as B
from agentrykit import clones as C
from agentrykit import contained as K
from agentrykit import do as DO
from agentrykit import launch as L
from agentrykit import merge
from agentrykit import strict
from agentrykit import strict_merge as SM
from agentrykit import worktree as W
from agentrykit._ccommon import ticket_branch
from agentrykit.util import project_id
from c_helpers import TempRepo, sh

CFG = '''
[commands]
gate = "test ! -e BROKEN"
worktree_setup = "echo set-up > .setup-ran && echo SETUP-OUT"
[worktree]
dir = "../wt"
'''


class Agent:
    """Stands in for `sudo -n -u ak-agent ak-agent-entry repo …`: runs the verb here and records it."""

    def __init__(self):
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str]) -> subprocess.CompletedProcess:
        self.calls.append(list(args))
        out, err = io.StringIO(), io.StringIO()
        old = os.environ.get("AK_SIDE")
        os.environ["AK_SIDE"] = "agent"
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = E.main(["agent", "repo", *args], is_agent=lambda: True)
        finally:
            if old is None:
                os.environ.pop("AK_SIDE", None)
            else:
                os.environ["AK_SIDE"] = old
        return subprocess.CompletedProcess(args, rc, out.getvalue(), err.getvalue())

    def verbs(self) -> list[str]:
        return [c[0] for c in self.calls]


KIT_PARENT = str(Path(agentrykit.__file__).resolve().parent.parent)


class Gate:
    """Stands in for `sudo -n -u ak-gate ak-gate-entry …`: the gate side in its own process, cwd its HOME."""

    def __init__(self, home: Path):
        self.home = home
        self.home.mkdir(parents=True, exist_ok=True)
        self.calls: list[list[str]] = []
        self.before = None          # a hook run before each verb (to move main during a gate)

    def __call__(self, args, *, log=None, timeout=None):
        self.calls.append(list(args))
        if self.before:
            self.before(list(args))
        code = (f"import sys, agentrykit.strict_merge as S; S.GATE_HOME = {str(self.home)!r}; "
                "sys.exit(S.gate_main(sys.argv[1:]))")
        env = {**os.environ, "AK_SIDE": "gate", "PYTHONPATH": KIT_PARENT}
        cmd = [sys.executable, "-c", code, *args]
        if log is None:
            return subprocess.run(cmd, cwd=self.home, env=env, capture_output=True, text=True,
                                  stdin=subprocess.DEVNULL)
        with log.open("w") as fh:
            return subprocess.run(cmd, cwd=self.home, env=env, stdout=fh, stderr=subprocess.STDOUT,
                                  stdin=subprocess.DEVNULL, timeout=timeout)

    def runs(self) -> list[list[str]]:
        return [c for c in self.calls if c[0] == "run"]


class Base(unittest.TestCase):
    def setUp(self):
        self.repo = TempRepo(CFG)
        self.root = self.repo.root
        self.agent_home = self.repo.base / "agent-home"
        self.state_base = self.repo.base / "var-lib"
        import pwd
        self.xfer = self.state_base / pwd.getpwuid(os.getuid()).pw_name / "xfer"
        self.xfer.mkdir(parents=True)
        self.agent = Agent()
        self.pid = project_id(self.root)
        self.agent_patch = mock.patch.object(C, "run_agent", self.agent)
        for p in (mock.patch.object(C, "AGENT_HOME", str(self.agent_home)),
                  mock.patch.object(C, "STATE_BASE", str(self.state_base)),
                  self.agent_patch):
            p.start()
            self.addCleanup(p.stop)
        self.cfg = B.kit_config(self.root)

    def tearDown(self):
        self.repo.cleanup()

    def new(self, ticket="T-1", **kw):
        return C.new(self.root, ticket, cfg=self.cfg, runner=self.agent, **kw)

    def head(self, ref, cwd=None):
        return sh(f"git rev-parse {ref}", cwd or self.root)


class MirrorAndClone(Base):
    def test_new_clones_from_a_bundled_mirror_on_the_ticket_branch(self):
        path = self.new()
        self.assertEqual(path, self.agent_home / "clones" / self.pid / "T-1")
        mirror = self.agent_home / "repos" / f"{self.pid}.git"
        self.assertEqual(sh("git rev-parse --is-bare-repository", mirror), "true")
        self.assertEqual(self.head("main", mirror), self.head("main"))
        self.assertEqual(sh("git rev-parse --abbrev-ref HEAD", path), ticket_branch("T-1"))
        self.assertEqual(self.head("HEAD", path), self.head("main"))
        # --shared: the clone uses the mirror's objects, it does not copy them
        alt = (path / ".git" / "objects" / "info" / "alternates").read_text()
        self.assertIn(str(mirror), alt)
        # no worktree of the main repo, no ticket branch in it
        self.assertEqual(len(sh("git worktree list", self.root).splitlines()), 1)
        self.assertEqual(sh("git branch --list 'agentrykit/*'", self.root), "")
        # the bundle was handed over and removed
        self.assertEqual(list(self.xfer.iterdir()), [])

    def test_setup_runs_as_the_agent_in_the_clone_and_its_output_is_logged(self):
        logs = self.repo.base / "logs"
        path = self.new(log_dir=logs)
        self.assertTrue((path / ".setup-ran").exists())
        self.assertFalse((self.root / ".setup-ran").exists())
        setup = [c for c in self.agent.calls if c[0] == "setup"]
        self.assertEqual(setup, [["setup", self.pid, "T-1", "--", self.cfg["commands"]["worktree_setup"]]])
        self.assertIn("SETUP-OUT", (logs / "wt-setup-T-1.log").read_text())

    def test_setup_is_not_run_when_the_command_is_not_trusted(self):
        with mock.patch("agentrykit.trust.allowed", return_value=False):
            path = self.new()
        self.assertNotIn("setup", self.agent.verbs())
        self.assertFalse((path / ".setup-ran").exists())

    def test_a_second_new_keeps_the_clone_and_does_not_rerun_setup(self):
        path = self.new()
        (path / "work.txt").write_text("mine\n")
        self.assertEqual(self.new(), path)
        self.assertEqual((path / "work.txt").read_text(), "mine\n")
        self.assertEqual(self.agent.verbs().count("setup"), 1)

    def test_a_user_with_no_gitconfig_can_commit_in_the_clone_as_agentrykit_agent(self):
        # ak-agent has no ~/.gitconfig; without one `git commit` stops at "Author identity unknown"
        with mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}):
            path = self.new()
            (path / "w.txt").write_text("w\n")
            sh("git add -A && git commit -qm w", path)
            self.assertEqual(sh("git log -1 --format=%an/%ae", path), "agentrykit agent/ak-agent@agentrykit.invalid")
            sh("git config --unset user.email && git config user.name Sam", path)   # an older clone: filled in, kept
            self.new()
            self.assertEqual(sh("git config user.name", path), "Sam")
            self.assertEqual(sh("git config user.email", path), "ak-agent@agentrykit.invalid")

    def test_refresh_sends_only_what_the_mirror_lacks(self):
        self.new()
        self.repo.commit_on(self.root, "app.txt", "v2\n")
        sent = []
        real = C.git

        def spy(*args, **kw):
            if args[:2] == ("bundle", "create"):
                sent.append(args)
            return real(*args, **kw)
        with mock.patch.object(C, "git", spy):
            C.refresh_mirror(self.root, self.cfg, runner=self.agent)
        self.assertEqual(len(sent), 1)
        self.assertTrue(any(a.startswith("^") for a in sent[0]), sent)      # incremental: ^<mirror's main>
        mirror = self.agent_home / "repos" / f"{self.pid}.git"
        self.assertEqual(self.head("main", mirror), self.head("main"))
        # nothing new: no bundle at all
        sent.clear()
        with mock.patch.object(C, "git", spy):
            C.refresh_mirror(self.root, self.cfg, runner=self.agent)
        self.assertEqual(sent, [])

    def test_a_mirror_that_lost_the_base_gets_a_full_bundle(self):
        self.new()
        self.repo.commit_on(self.root, "app.txt", "v2\n")
        lied = self.head("main~0")                                  # the agent claims a sha it does not have
        real = self.agent

        def runner(args):
            if args[0] == "head":
                return subprocess.CompletedProcess(args, 0, lied + "\n", "")
            return real(args)
        mirror = self.agent_home / "repos" / f"{self.pid}.git"
        sh(f"git update-ref -d refs/heads/main && git gc -q --prune=now", mirror)
        self.repo.commit_on(self.root, "app.txt", "v3\n")
        C.refresh_mirror(self.root, self.cfg, runner=runner)
        self.assertEqual(self.head("main", mirror), self.head("main"))

    def test_a_rewritten_main_is_sent_in_full(self):
        self.new()
        sh("git commit -q --amend -m rewritten", self.root)
        C.refresh_mirror(self.root, self.cfg, runner=self.agent)
        mirror = self.agent_home / "repos" / f"{self.pid}.git"
        self.assertEqual(self.head("main", mirror), self.head("main"))

    def test_remove_refuses_uncommitted_work_unless_forced(self):
        path = self.new()
        (path / "half.txt").write_text("x\n")
        with self.assertRaises(C.CloneError):
            C.remove(self.root, "T-1", runner=self.agent)
        self.assertTrue(path.exists())
        C.remove(self.root, "T-1", force=True, runner=self.agent)
        self.assertFalse(path.exists())
        self.assertEqual(C.remove(self.root, "T-1", runner=self.agent), "none")

    def test_list_names_each_clone(self):
        self.new("T-1")
        p2 = self.new("T-2")
        (p2 / "x").write_text("x")
        rows = {r["ticket"]: r for r in C.list_clones(self.root, runner=self.agent)}
        self.assertEqual(set(rows), {"T-1", "T-2"})
        self.assertEqual((rows["T-1"]["dirty"], rows["T-2"]["dirty"]), (True, True))   # .setup-ran is untracked
        self.assertEqual(rows["T-1"]["branch"], ticket_branch("T-1"))


class BringBack(Base):
    def test_the_branch_comes_back_to_a_quarantine_ref_and_main_does_not_move(self):
        path = self.new()
        main0 = self.head("main")
        self.repo.commit_on(path, "feature.txt", "f\n")
        ref = C.bring_back(self.root, "T-1", self.cfg, runner=self.agent)
        self.assertEqual(ref, "refs/agentrykit/incoming/T-1")
        self.assertEqual(self.head(ref), self.head("HEAD", path))
        self.assertEqual(self.head("main"), main0)
        self.assertEqual(sh("git branch --list 'agentrykit/*'", self.root), "")
        self.assertEqual(list(self.xfer.iterdir()), [])

    def test_nothing_of_its_own_brings_nothing_back(self):
        self.new()
        self.assertIsNone(C.bring_back(self.root, "T-1", self.cfg, runner=self.agent))
        self.assertNotIn("bundle", self.agent.verbs())

    def test_a_bad_bundle_is_refused_before_any_fetch(self):
        path = self.new()
        self.repo.commit_on(path, "feature.txt", "f\n")
        real = self.agent

        def runner(args):
            if args[0] == "bundle":
                Path(args[4]).write_bytes(b"# v2 git bundle\nnot a bundle\n")
                return subprocess.CompletedProcess(args, 0, "", "")
            return real(args)
        with self.assertRaises(C.CloneError):
            C.bring_back(self.root, "T-1", self.cfg, runner=runner)
        self.assertNotIn("incoming", sh("git for-each-ref", self.root))

    def test_the_owner_never_runs_git_inside_an_agent_repo(self):
        """The clone's config is the agent's: a core.fsmonitor there would run as the owner if the owner's git
        ever read it. Every owner-side step reads bundles and the agent's stdout only."""
        path = self.new()
        marker = self.repo.base / "fsmonitor.log"
        hook = self.repo.base / "hook.sh"
        hook.write_text(f'#!/bin/sh\necho "${{AK_SIDE:-owner}}" >> {marker}\n')
        hook.chmod(0o755)
        mirror = self.agent_home / "repos" / f"{self.pid}.git"
        for repo in (path, mirror):
            sh(f"git config core.fsmonitor {hook}", repo)
        with mock.patch.dict(os.environ, {"AK_SIDE": "agent"}):      # the worker's own commit, as the agent
            self.repo.commit_on(path, "feature.txt", "f\n")
        (path / "loose.txt").write_text("x")
        self.repo.commit_on(self.root, "app.txt", "v2\n")
        C.refresh_mirror(self.root, self.cfg, runner=self.agent)
        C.list_clones(self.root, runner=self.agent)
        C.status(self.root, "T-1", runner=self.agent)
        C.bring_back(self.root, "T-1", self.cfg, runner=self.agent)
        C.remove(self.root, "T-1", force=True, runner=self.agent)
        sides = set(marker.read_text().split()) if marker.exists() else set()
        self.assertNotIn("owner", sides)
        self.assertIn("agent", sides)        # the hook does fire, for the agent's own git


class AgentVerbs(Base):
    def run_verb(self, *args):
        return self.agent(list(args))

    def test_names_cannot_leave_the_agent_dirs(self):
        for bad in ("../x", "a/b", ".hidden", "", "x" * 65, "T-1\n"):
            r = self.run_verb("clone", self.pid, bad, "main")
            self.assertEqual(r.returncode, 2, bad)
            r = self.run_verb("rm", bad, "T-1")
            self.assertEqual(r.returncode, 2, bad)
        self.assertFalse((self.agent_home / "clones").exists())

    def test_unknown_verbs_and_wrong_arity_are_refused(self):
        self.assertEqual(self.run_verb("exec", "sh").returncode, 2)
        self.assertEqual(self.run_verb("head", self.pid).returncode, 2)
        self.assertEqual(self.run_verb().returncode, 2)

    def test_fetch_takes_only_a_bundle_path(self):
        self.assertNotEqual(self.run_verb("fetch", self.pid, "main", str(self.root)).returncode, 0)
        self.assertFalse((self.agent_home / "repos" / f"{self.pid}.git").exists())

    def test_bundle_writes_only_into_a_file_the_owner_made(self):
        path = self.new()
        self.repo.commit_on(path, "feature.txt", "f\n")
        out = self.xfer / "new.bundle"
        r = self.run_verb("bundle", self.pid, "T-1", "main", str(out))
        self.assertEqual(r.returncode, 1)
        self.assertFalse(out.exists())

    def test_only_the_agent_user_runs_repo_verbs(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = E.main(["agent", "repo", "list", self.pid], is_agent=lambda: False)
        self.assertEqual(rc, 2)
        self.assertIn("ak-agent", err.getvalue())

    def test_the_owner_side_calls_sudo_and_the_fixed_entry(self):
        self.assertEqual(C.ENTRY, ["sudo", "-n", "-u", "ak-agent", "/opt/agentrykit/libexec/ak-agent-entry", "repo"])
        real = self.agent_patch.temp_original
        with mock.patch("subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, "", "")
            real(["list", "p"])
        argv = run.call_args.args[0]
        self.assertEqual(argv, C.ENTRY + ["list", "p"])
        self.assertIs(run.call_args.kwargs["stdin"], subprocess.DEVNULL)


class StrictWiring(Base):
    def setUp(self):
        super().setUp()
        self.gate = Gate(self.repo.base / "gate-home")
        for p in (mock.patch.object(strict, "tier", return_value=strict.STRICT),
                  mock.patch.object(SM, "GATE_HOME", str(self.gate.home)),
                  mock.patch.object(SM, "run_gate", self.gate)):
            p.start()
            self.addCleanup(p.stop)

    def test_wt_new_and_rm_use_clones_in_the_strict_tier(self):
        path = W.new(self.root, "T-1", cfg=self.cfg)
        self.assertEqual(path, C.clone_path(self.pid, "T-1"))
        self.assertEqual(len(sh("git worktree list", self.root).splitlines()), 1)
        self.assertTrue((self.repo.state / "logs" / "wt-setup-T-1.log").exists())
        with self.assertRaises(Exception):
            W.new(self.root, "T-2", cfg=self.cfg, base="main~0")
        self.assertEqual(W.remove(self.root, "T-1", force=True, cfg=self.cfg), str(path))
        self.assertFalse(path.exists())

    def test_the_agent_user_cannot_make_clones(self):
        with mock.patch.object(strict, "is_agent_user", return_value=True), self.assertRaises(Exception) as cm:
            W.new(self.root, "T-1", cfg=self.cfg)
        self.assertIn("owner", str(cm.exception))
        self.assertEqual(self.agent.calls, [])

    def test_wt_list_shows_clones(self):
        self.new("T-1")
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.object(W, "repo_root", return_value=self.root):
            rc = W._cmd_list(mock.Mock(all=False, json=True))
        self.assertEqual(rc, 0)
        rows = json.loads(out.getvalue())
        self.assertEqual([(r["ticket"], r["clone"]) for r in rows], [("T-1", True)])

    def test_contained_switch_point_names_the_clones_git_dir_without_running_git(self):
        path = self.new()
        with mock.patch.object(K.util, "run", side_effect=AssertionError("git ran")):
            allow, deny = K.git_write_paths(path, self.root)
        self.assertEqual((allow, deny), ([str(path / ".git")], []))
        # a worktree outside the clones dir keeps the old rule (git is asked)
        allow, deny = K.git_write_paths(self.root, self.root)
        self.assertEqual(allow, [])

    def test_ak_do_runs_the_worker_as_the_agent_in_a_clone_and_merges_what_comes_back(self):
        launched = []

        def agent_launch(root, cfg, role, ticket, argv, env, cwd):
            launched.append({"ticket": ticket, "cwd": Path(cwd), "env": env})
            return "ab" * 16

        def worker(argv, env, cwd, pidf):
            self.assertEqual(argv, L.AGENT_ENTRY)            # the owner's process runs only sudo + the entry
            clone = launched[-1]["cwd"]
            os.environ["AK_SIDE"] = "agent"
            try:
                (clone / "health.txt").write_text("ok\n")
                sh("git add health.txt && git commit -qm work", clone)
                (clone / "left.txt").write_text("left\n")     # left uncommitted: `ak do` has the agent commit it
            finally:
                os.environ.pop("AK_SIDE")
            return 0
        attached = []
        out: list[str] = []
        with mock.patch.object(L, "agent_launch", agent_launch), \
                mock.patch.object(L, "attach_launch", lambda lid, pid: attached.append((lid, pid))):
            rc = DO.do(self.root, "Add a health file", worker=worker, ask=lambda q: True,
                       show=lambda wt, main: out.append(sh(f"git diff --stat {main}...HEAD", wt)), log=out.append)
        self.assertEqual(rc, merge.OK, out)
        tid = B.Board(self.repo.state).all()[-1]["id"]
        self.assertEqual(launched[0]["ticket"], tid)
        self.assertEqual(launched[0]["cwd"], C.clone_path(self.pid, tid))
        self.assertEqual(launched[0]["env"]["AGENTRYKIT_ONESHOT"], "1")
        self.assertEqual(attached, [("ab" * 16, os.getpid())])
        self.assertTrue(any("health.txt" in line and "left.txt" in "".join(out) for line in out), out)
        self.assertEqual((self.root / "health.txt").read_text(), "ok\n")
        self.assertEqual((self.root / "left.txt").read_text(), "left\n")
        self.assertFalse((self.root / ".setup-ran").exists())
        self.assertEqual(B.Board(self.repo.state).get(tid)["status"], "done")
        self.assertFalse(C.clone_path(self.pid, tid).exists())                  # clean clone removed
        self.assertEqual(len(sh("git worktree list", self.root).splitlines()), 1)

    def test_ak_do_keeps_a_clone_with_uncommitted_work_when_the_commit_fails(self):
        def worker(argv, env, cwd, pidf):
            tid = B.Board(self.repo.state).all()[-1]["id"]
            (C.clone_path(self.pid, tid) / "half.txt").write_text("x\n")
            return 0
        real = self.agent

        def broken(args):
            if args[0] == "commit":
                return subprocess.CompletedProcess(args, 1, "", "pre-commit hook said no")
            return real(args)
        out: list[str] = []
        with mock.patch.object(C, "run_agent", broken), \
                mock.patch.object(L, "agent_launch", lambda *a: "cd" * 16), \
                mock.patch.object(L, "attach_launch", lambda *a: None):
            rc = DO.do(self.root, "Half a task", worker=worker, ask=lambda q: True, show=lambda *a: None,
                       log=out.append)
        self.assertEqual(rc, merge.CANNOT)
        tid = B.Board(self.repo.state).all()[-1]["id"]
        self.assertTrue((C.clone_path(self.pid, tid) / "half.txt").exists())
        self.assertIn("uncommitted work kept", B.Board(self.repo.state).get(tid)["notes"][-1]["text"])

    def test_launch_display_env_carries_oneshot(self):
        self.assertIn("AGENTRYKIT_ONESHOT", L.DISPLAY_ENV)


if __name__ == "__main__":
    unittest.main()
