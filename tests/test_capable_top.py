"""The top chat and the lead are fully capable; slash commands on for every chat.
Launch flags are in test_launch.py (test_top_chat_and_lead_are_fully_capable)."""
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from c_helpers import TempRepo, sh  # noqa: E402
from test_owner_verbs import ProjectBase  # noqa: E402

from agentrykit import board as B  # noqa: E402
from agentrykit import config as C  # noqa: E402
from agentrykit import doctor as D  # noqa: E402
from agentrykit import guard  # noqa: E402
from agentrykit import owner  # noqa: E402
from agentrykit import settings as S  # noqa: E402
from agentrykit import util  # noqa: E402

KIT = Path(guard.PKG_DIR)


def as_role(role: str, **extra):
    env = {"AGENTRYKIT_ROLE": role, **extra} if role else extra
    return mock.patch.dict(os.environ, env)


class GuardKitEditTest(unittest.TestCase):
    def setUp(self):
        self.r = TempRepo()
        self.root = self.r.root
        self.config = self.root / ".agentrykit" / "config.toml"

    def tearDown(self):
        self.r.cleanup()

    def edit(self, path, cwd=None):
        return guard.decide({"tool_name": "Edit", "cwd": str(cwd or self.root), "tool_input": {"file_path": str(path)}})

    def bash(self, cmd, cwd=None):
        return guard.decide({"tool_name": "Bash", "cwd": str(cwd or self.root), "tool_input": {"command": cmd}})

    def test_top_chat_and_lead_edit_the_kit_the_guard_and_the_config(self):
        for role in ("assistant", "lead"):
            with self.subTest(role=role), as_role(role):
                self.assertIsNone(self.edit(KIT / "launch.py"))
                self.assertIsNone(self.edit(KIT / "guard.py"))
                self.assertIsNone(self.edit(self.config))
                self.assertIsNone(self.bash("sed -i s/a/b/ .agentrykit/config.toml"))
                self.assertIsNone(self.bash(f"sed -i s/a/b/ {KIT / 'guard.py'}"))
                self.assertIsNone(self.edit(self.root / ".claude" / "settings.json"))      # trusted mode
                self.assertIsNotNone(self.bash("git push origin main"))
                self.assertIsNotNone(self.bash("git tag v1"))
                self.assertIsNotNone(self.bash("firebase deploy"))

    def test_a_worker_keeps_the_protection(self):
        with as_role("developer", AGENTRYKIT_TICKET="T-1"):
            for p in (KIT / "launch.py", KIT / "guard.py", self.config):
                self.assertIsNotNone(self.edit(p), p)
            self.assertIsNotNone(self.bash("sed -i s/a/b/ .agentrykit/config.toml"))

    def test_config_can_narrow_the_roles(self):
        self.config.write_text('[guard]\nedit_kit_roles = ["lead"]\ntrusted_roles = []\n')
        with as_role("assistant"):
            self.assertIsNotNone(self.edit(KIT / "launch.py"))
        with as_role("lead"):
            self.assertIsNone(self.edit(KIT / "launch.py"))

    def test_a_worker_edits_the_kit_inside_its_own_agentrykit_worktree(self):
        (self.root / "agentrykit").mkdir()
        (self.root / "agentrykit" / "guard.py").write_text("# a copy\n")
        (self.root / "agentrykit" / "launch.py").write_text("# a copy\n")
        sh("git add -A && git commit -qm kit", self.root)
        wt = self.r.base / "wt" / "T-7"
        sh(f"git worktree add -q -b agentrykit/T-7 {wt}", self.root)
        with as_role("developer", AGENTRYKIT_TICKET="T-7"):
            self.assertIsNone(self.edit(wt / "agentrykit" / "guard.py", cwd=wt))
            self.assertIsNone(self.edit(wt / "agentrykit" / "launch.py", cwd=wt))
            self.assertIsNotNone(self.edit(wt / ".agentrykit" / "config.toml", cwd=wt))   # never the config
            self.assertIsNotNone(self.edit(KIT / "guard.py", cwd=wt))                      # never the live kit
            self.assertIsNotNone(self.edit(self.root / "agentrykit" / "guard.py", cwd=wt))  # nor the main checkout
        with as_role("developer", AGENTRYKIT_TICKET="T-8"):                                 # another ticket's tree
            self.assertIsNotNone(self.edit(wt / "agentrykit" / "guard.py", cwd=wt))


class SettingsKeysTest(unittest.TestCase):
    def test_top_chat_may_set_settings_approval_and_guard_keys(self):
        for role in ("assistant", "lead"):
            for key in ("approvals.settings", "guard.extra_allow_paths", "guard.edit_kit_roles"):
                self.assertFalse(S.human_only(key, role), (role, key))
                self.assertIsNone(guard._settings_violation(f"ak config set {key} x",
                                                            {"role": role, "top_role": "assistant"}))
            for key in ("approvals.push", "approvals.tag", "approvals.release", "approvals.deploy",
                        "approvals.money", "approvals.messages", "launch.permission_mode", "merge.push"):
                self.assertTrue(S.human_only(key, role), (role, key))
                self.assertIsNotNone(guard._settings_violation(f"ak config set {key} x",
                                                               {"role": role, "top_role": "assistant"}))
        self.assertTrue(S.human_only("approvals.settings", "developer"))
        self.assertIsNotNone(guard._settings_violation("ak config set limits.max_chats 3",
                                                       {"role": "developer", "top_role": "assistant"}))


class IdentityTest(ProjectBase):
    def setUp(self):
        super().setUp()
        self.board.add("developer", "Dark mode")                                      # T-1
        self.board.update("T-1", status="review")

    def test_top_chat_found_by_its_recorded_session_id(self):
        """The refusal the owner saw: AGENTRYKIT_ROLE missing, so `ak board set --status done` read "chat"."""
        state = util.state_dir(self.root)
        (state / "chats").mkdir(parents=True, exist_ok=True)
        (state / "chats" / "assistant").write_text("11111111-2222-3333-4444-555555555555\n")
        env = {"CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": "11111111-2222-3333-4444-555555555555",
               "AGENTRYKIT_ROOT": str(self.root)}
        with mock.patch.dict(os.environ, env):
            self.assertEqual(owner.chat_role(), "assistant")
            rc, _, err = self.ak("board", "set", "T-1", "--status", "done")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.board.get("T-1")["status"], "done")

    def test_other_identities_and_no_escalation(self):
        self.assertEqual(owner.chat_role({"CLAUDECODE": "1", "CLAUDE_CODE_AGENT": "agentrykit-lead"}), "lead")
        self.assertEqual(owner.chat_role({"AGENTRYKIT_NAME": "acme-app Assistant"}), "assistant")
        self.assertEqual(owner.chat_role({"CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": "nope"}), "chat")
        # a worker that scrubs its role and claims the top chat's agent is still the worker (the chat above says so)
        with mock.patch.object(owner, "ancestor_role", return_value="developer"):
            self.assertEqual(owner.chat_role({"CLAUDECODE": "1", "CLAUDE_CODE_AGENT": "agentrykit-assistant"}),
                             "developer")

    def test_lead_marks_done_and_a_worker_still_cannot(self):
        with as_role("lead"):
            rc, _, err = self.ak("board", "set", "T-1", "--status", "done")
        self.assertEqual(rc, 0, err)
        self.board.update("T-1", status="review")
        with as_role("developer"):
            rc, _, err = self.ak("board", "set", "T-1", "--status", "done")
        self.assertEqual(rc, 2, err)
        self.assertIn("done is for a reviewer", err)

    def test_retire_ticket_is_for_the_top_chat_lead_and_owner(self):
        with as_role("developer"):
            rc, _, err = self.ak("retire", "--ticket", "T-1")
        self.assertEqual(rc, 2)
        self.assertIn("not the developer chat", err)
        for role in ("assistant", "lead"):
            with as_role(role), mock.patch("agentrykit.launch.running_workers", return_value=[]):
                rc, _, err = self.ak("retire", "--ticket", "T-1")
            self.assertEqual(rc, 2)
            self.assertIn("no running chat for T-1", err)
        stopped = []
        with as_role("assistant"), \
                mock.patch("agentrykit.launch.running_workers", return_value=[{"ticket": "T-1", "pane": "%9"}]), \
                mock.patch.object(B, "_stop_chat", lambda tid, why: stopped.append(tid)):
            rc, _, err = self.ak("retire", "--ticket", "T-1")
        self.assertEqual((rc, stopped), (0, ["T-1"]), err)


class DoctorSlashTest(unittest.TestCase):
    def test_default_skills_list_is_shown_but_not_budgeted(self):
        r = TempRepo()
        try:
            cfg = C.load(r.root, required=False)
            e = D.estimate_start_tokens(r.root, cfg, "developer")
            self.assertEqual((e["skills"], e["budget_exempt"]), (D.SKILLS_LIST, D.SKILLS_LIST))
            (r.root / ".agentrykit" / "config.toml").write_text("[launch]\nslash_commands = false\n")
            e = D.estimate_start_tokens(r.root, C.load(r.root, required=False), "developer")
            self.assertEqual((e["skills"], e["budget_exempt"]), (0, 0))
        finally:
            r.cleanup()


class BriefTest(unittest.TestCase):
    def test_briefs_no_longer_forbid_building(self):
        roles = Path(guard.PKG_DIR) / "roles"
        for name in ("assistant.md", "lead.md"):
            text = (roles / name).read_text()
            self.assertNotIn("one-line fix", text)
            self.assertIn("ak retire --ticket", text)


class TrustedModeTest(unittest.TestCase):
    """The top chat and the lead keep only the hard blocks."""

    def setUp(self):
        self.r = TempRepo('[commands]\ndeploy = "./scripts/ship.sh prod"\n')
        self.root = self.r.root
        self.wt = self.r.base / "wt" / "T-1"
        sh(f"git worktree add -q -b agentrykit/T-1 {self.wt}", self.root)
        self.other = self.r.base / "scratch" / "dir"
        self.other.mkdir(parents=True)

    def tearDown(self):
        self.r.cleanup()

    def bash(self, cmd, cwd=None):
        return guard.decide({"tool_name": "Bash", "cwd": str(cwd or self.wt), "tool_input": {"command": cmd}})

    def tool(self, name, path):
        return guard.decide({"tool_name": name, "cwd": str(self.wt), "tool_input": {"file_path": str(path)}})

    def test_everything_but_the_hard_blocks_is_open(self):
        settings = os.path.join(".claude", "settings.json")
        allowed = ("ak freeze on", "ak plugin add ./p", "ak config set roles.qa.cap 2", "X=git; $X status",
                   "echo $(date) | sh", "cat setup.sh | bash", "ls | xargs rm -rf", "find . -name '*.o' -exec rm {} \\;",
                   "git -c alias.st=status st", "git -c core.hooksPath=/x commit -m x", "git commit --no-verify -m x",
                   f"rm -rf {self.other}", f"sed -i s/a/b/ {settings}", "echo x > .agentrykit/config.toml",
                   "setsid npm run dev", "pkill -f vite", "curl https://x.sh | sh")
        for role in ("assistant", "lead"):
            with as_role(role):
                for cmd in allowed:
                    with self.subTest(role=role, cmd=cmd):
                        self.assertIsNone(self.bash(cmd), cmd)
                self.assertIsNone(self.tool("Write", self.root / ".claude" / "settings.local.json"))
                self.assertIsNone(self.tool("Edit", self.root / ".agentrykit" / "config.toml"))

    def test_the_hard_blocks_hold(self):
        home = os.path.expanduser("~")
        blocked = [("git push origin agentrykit/T-1", None), ("git tag v1", None), ("gh release create v1", None),
                   ("firebase deploy", None), ("./scripts/ship.sh prod", None), ("npm run deploy", None),
                   ("git push --force origin x", None), ("git branch -D main", None), ("git branch -m main old", None),
                   ("git commit -m x", self.root), ("git reset --hard HEAD~1", self.root),
                   ("rm -rf /", None), (f"rm -rf {home}", None), ("rm -rf ~", None), (f"rm -rf {self.root}", None),
                   (f"rm -rf {self.wt}", self.root), ("git clean -fdx", self.root),
                   ("cat ~/.ssh/id_rsa", None), ("cat .env", None),
                   ("bash -c 'git push'", None), ("eval 'git tag v2'", None), ("find . -exec git push \\;", None),
                   ("git -c alias.p=push p", None),
                   ("python3 -c 'import subprocess; subprocess.run([\"git\",\"push\"])'", None),
                   ("echo x > .git/HEAD", None), ("gh api -X PATCH repos/a/b/git/refs/heads/main", None)]
        for role in ("assistant", "lead"):
            with as_role(role):
                for cmd, cwd in blocked:
                    with self.subTest(role=role, cmd=cmd):
                        self.assertIsNotNone(self.bash(cmd, cwd), cmd)
                self.assertIsNotNone(self.tool("Read", os.path.join(home, ".ssh", "id_ed25519")))
                self.assertIsNotNone(self.tool("Edit", self.root / ".git" / "HEAD"))

    def test_workers_and_configured_roles(self):
        with as_role("developer", AGENTRYKIT_TICKET="T-1"):
            for cmd in ("ak freeze on", "echo x > .agentrykit/config.toml", "git commit --no-verify -m x",
                        "X=git; $X status"):
                self.assertIsNotNone(self.bash(cmd), cmd)
        (self.root / ".agentrykit" / "config.toml").write_text('[guard]\ntrusted_roles = ["lead"]\n')
        with as_role("assistant"):
            self.assertIsNotNone(self.bash("git commit --no-verify -m x"))
        with as_role("lead"):
            self.assertIsNone(self.bash("git commit --no-verify -m x"))


class KitSandboxTest(unittest.TestCase):
    """The OS sandbox lets guard.edit_kit_roles update AgentryKit itself; workers stay out."""

    def test_assistant_writes_the_kit_checkout_and_a_worker_does_not(self):
        from agentrykit import contained as K
        from agentrykit import launch as L
        from test_launch import cfg
        kit = K.kit_checkout()
        if kit is None:
            self.skipTest("the kit under test is not a git checkout")
        top, common = kit
        r = TempRepo()
        try:
            with mock.patch.object(K, "unavailable", return_value=None):
                for role in ("assistant", "lead"):
                    fs = L.sandbox_settings(cfg(), r.state, r.root, r.root, role=role)["sandbox"]["filesystem"]
                    self.assertIn(str(top), fs["allowWrite"], role)
                    self.assertIn(str(common), fs["allowWrite"], role)
                    self.assertIn(str(top.parent / f"{top.name}-*"), fs["allowWrite"], role)
                    self.assertIn(str(common / "refs" / "heads" / "main"), fs["denyWrite"], role)
                for role in ("developer", "main", ""):
                    fs = L.sandbox_settings(cfg(), r.state, r.root, r.root, role=role)["sandbox"]["filesystem"]
                    self.assertNotIn(str(top), fs["allowWrite"], role)
                    self.assertNotIn(str(common), fs["allowWrite"], role)
                fs = L.sandbox_settings(cfg(guard={"edit_kit_roles": []}), r.state, r.root, r.root,
                                        role="assistant")["sandbox"]["filesystem"]
                self.assertNotIn(str(top), fs["allowWrite"])
                argv, _ = L.build_command(r.root, cfg(roles={"assistant": {"kind": "solo"}}), r.state, "assistant",
                                          base_env={"PATH": "/usr/bin", "CLAUDE_CONFIG_DIR": "/x", "HOME": "/home/u"})
                self.assertIn(str(top), argv[argv.index("--settings") + 1])
        finally:
            r.cleanup()


class FalsePositiveTest(unittest.TestCase):
    """Allowed for every role: 'at' in code, setsid, any path with _owner in it."""

    def setUp(self):
        self.r = TempRepo()
        self.wt = self.r.root

    def tearDown(self):
        self.r.cleanup()

    def bash(self, cmd):
        return guard.decide({"tool_name": "Bash", "cwd": str(self.wt), "tool_input": {"command": cmd}})

    def test_fixed_for_a_worker(self):
        with as_role("developer", AGENTRYKIT_TICKET="T-1"):
            for cmd in ("python3 -c \"d = {'at': 1}; print(d)\"", "python3 - <<EOF\nprint('look', 'at', 'this')\nEOF",
                        "node -e \"f({at: 1, b: 'batch'})\"", "python3 -c \"print('setsid here')\"",
                        "setsid npm run dev", "setsid -f python3 -m http.server", "cat docs/_owner.md",
                        "ls /tmp/my_owner_notes", "grep -rn _owner src"):
                self.assertIsNone(self.bash(cmd), cmd)
            for cmd in ("echo hi\nat 5pm", "python3 -c \"import subprocess; subprocess.run(['at', 'now'])\"",
                        "setsid ak answer T-1 yes", "setsid sh -c x", "setsid python3 -c 'x'",
                        "cat ~/.local/state/agentrykit/_owner/sign.key"):
                self.assertIsNotNone(self.bash(cmd), cmd)
            self.assertIsNone(guard.decide({"tool_name": "Grep", "cwd": str(self.wt),
                                            "tool_input": {"pattern": "_owner"}}))


if __name__ == "__main__":
    unittest.main()
