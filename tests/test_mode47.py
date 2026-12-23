"""47 mode (`launch.mode47`, `ak --47`): no guardrails, switched on only by the owner."""
import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import config as C
from agentrykit import guard
from agentrykit import launch as L
from agentrykit import owner, ownerstate
from agentrykit import profile as P
from c_helpers import TempRepo
from test_launch import cfg


def bash(cmd: str, cwd: str) -> dict:
    return {"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": cwd}


class Mode47Test(unittest.TestCase):
    def setUp(self):
        self.r = TempRepo('[lead]\nmode = "none"\n[roles.developer]\n')
        self.root = self.r.root
        self.state = self.r.base / "state"
        os.environ["AGENTRYKIT_ROLE"] = "developer"
        os.environ.pop("AGENTRYKIT_47", None)

    def tearDown(self):
        os.environ.pop("AGENTRYKIT_ROLE", None)
        os.environ.pop("AGENTRYKIT_47", None)
        self.r.cleanup()

    def blocked(self, cmd: str) -> str | None:
        return guard.decide(bash(cmd, str(self.root)))

    def test_off_by_default_and_the_guard_still_blocks(self):
        self.assertFalse(guard.mode47_on(self.root))
        self.assertTrue(self.blocked("git push origin main"))
        self.assertTrue(self.blocked("cat ~/.aws/credentials"))

    def test_project_switch_lifts_every_guardrail(self):
        ownerstate.set_mode47(self.root, True)
        self.assertTrue(guard.mode47_on(self.root))
        for cmd in ("git push origin main", "cat ~/.aws/credentials", "git -C . reset --hard", "pkill -f claude"):
            self.assertIsNone(self.blocked(cmd), cmd)
        self.assertIsNone(guard.decide({"tool_name": "mcp__claude_ai_Slack__slack_send_message",
                                        "tool_input": {}, "cwd": str(self.root)}))

    def test_machine_default_and_project_override(self):
        ownerstate.set_mode47(None, True)
        self.assertTrue(guard.mode47_on(self.root))
        self.assertTrue(guard.mode47_on(None))                # the machine-wide main chat follows the default
        ownerstate.set_mode47(self.root, False)               # this project stays on the safer mode
        self.assertFalse(guard.mode47_on(self.root))
        ownerstate.set_mode47(self.root, None)
        self.assertTrue(guard.mode47_on(self.root))

    def test_run_token_only_counts_when_the_owner_minted_it(self):
        self.assertFalse(guard.mode47_on(self.root, {"AGENTRYKIT_47": "0" * 32}))
        tok = ownerstate.new_mode47_run()
        self.assertTrue(guard.mode47_on(self.root, {"AGENTRYKIT_47": tok}))

    def test_a_chat_cannot_start_47_itself(self):
        self.assertIn("owner's switch", self.blocked("AGENTRYKIT_47=abc ak launch developer"))
        with mock.patch.object(owner, "chat_role", return_value="developer"):
            with self.assertRaises(C.ConfigError):
                C.set_key(self.root, "launch.mode47", "true")
            with self.assertRaises(P.ProfileError):
                P.set_key("launch.mode47", "true")
        self.assertEqual(guard.mode47_owner(), {})
        self.assertTrue(self.blocked(f"echo '{{}}' > {guard.mode47_file()}"))   # the owner's folder stays shut

    def test_owner_config_set_writes_the_switch(self):
        os.environ.pop("AGENTRYKIT_ROLE")
        with mock.patch.object(owner, "refusal", return_value=None), \
                mock.patch.object(owner, "chat_role", return_value=None):
            C.set_key(self.root, "launch.mode47", "true")
            self.assertTrue(guard.mode47_on(self.root))
            C.set_key(self.root, "launch.mode47", "false")
            self.assertFalse(guard.mode47_on(self.root))
            C.unset_key(self.root, "launch.mode47")
            P.set_key("launch.mode47", "true")
            self.assertTrue(guard.mode47_on(self.root))
            P.unset_key("launch.mode47")
            self.assertFalse(guard.mode47_on(self.root))

    def test_repo_file_alone_does_not_turn_it_on(self):
        f = self.root / ".agentrykit" / "config.toml"
        f.parent.mkdir(exist_ok=True)
        f.write_text("[launch]\nmode47 = true\n")
        self.assertFalse(guard.mode47_on(self.root))
        self.assertTrue(self.blocked("git push origin main"))

    def build(self, role="developer"):
        env = {"PATH": "/usr/bin", "CLAUDE_CONFIG_DIR": "/x", "HOME": "/home/u"}
        c = cfg(launch={"permission_mode": "acceptEdits"})
        return L.build_command(self.root, c, self.state, role, ticket="T-1", base_env=env)[0]

    def test_launch_gives_full_power_in_47(self):
        argv = self.build()
        self.assertTrue(any(a.startswith("--tools=") for a in argv))
        self.assertIn("--setting-sources", argv)
        ownerstate.set_mode47(self.root, True)
        argv = self.build()
        self.assertFalse(any(a.startswith("--tools=") for a in argv))
        self.assertNotIn("--setting-sources", argv)
        self.assertNotIn("--strict-mcp-config", argv)
        self.assertNotIn("--chrome", argv)                  # browser work goes through Ardia
        self.assertIn("--dangerously-skip-permissions", argv)
        self.assertNotIn("--permission-mode", argv)

    def test_a_project_that_leaves_out_its_own_settings_does_so_for_every_chat(self):
        """A bot's repo: .claude/settings.json is the bot's runtime file and denies Bash(*); a deny beats
        --dangerously-skip-permissions, so the project sets launch.setting_sources without "project"."""
        env = {"PATH": "/usr/bin", "CLAUDE_CONFIG_DIR": "/x", "HOME": "/home/u"}
        c = cfg(launch={"setting_sources": "user,local"}, roles={"assistant": {"kind": "solo"}})
        ownerstate.set_mode47(self.root, True)
        for role, ticket in (("developer", "T-1"), ("assistant", "")):
            argv = L.build_command(self.root, c, self.state, role, ticket=ticket, base_env=env)[0]
            self.assertEqual(argv[argv.index("--setting-sources") + 1], "user,local", role)
        c = cfg(launch={"setting_sources": "project"}, roles={"assistant": {"kind": "solo"}})
        argv = L.build_command(self.root, c, self.state, "assistant", base_env=env)[0]
        self.assertNotIn("--setting-sources", argv)        # the default is unchanged: 47 and top chats read all

    def test_remote_control_only_on_the_top_chat_named_for_its_project(self):
        """The phone lists only each project's assistant (and Home's main chat), each titled with its project;
        every worker, reviewer and lead chat starts with Remote Control off whatever the account's settings say."""
        import json as J
        env = {"PATH": "/usr/bin", "CLAUDE_CONFIG_DIR": "/x", "HOME": "/home/u"}
        c = cfg(roles={"assistant": {"kind": "solo"}, "lead": {"kind": "solo"}})
        for on47 in (False, True):
            ownerstate.set_mode47(self.root, on47)
            top = L.build_command(self.root, c, self.state, "assistant", base_env=env)[0]
            self.assertIn("--remote-control=acme-app Assistant", top)
            self.assertTrue(J.loads(top[top.index("--settings") + 1])["remoteControlAtStartup"])
            for role, ticket in (("developer", "T-1"), ("lead", ""), ("assistant", "T-2")):
                argv = L.build_command(self.root, c, self.state, role, ticket=ticket, base_env=env)[0]
                self.assertFalse(any(a.startswith("--remote-control") for a in argv), (role, ticket))
                self.assertIs(J.loads(argv[argv.index("--settings") + 1])["remoteControlAtStartup"], False)
        named = L.build_command(self.root, c, self.state, "assistant", name="Assistant", base_env=env)[0]
        self.assertIn("--remote-control=acme-app · Assistant", named)

    @mock.patch.object(P, "load", return_value={"claude": {"config_dir": "/x"}})
    def test_apex_has_remote_control(self, _prof):
        home = self.r.base / "_home"
        argv, _ = L.build_home_command(home, "Home", "agent", base_env={"PATH": "/usr/bin", "HOME": "/home/u"})
        self.assertIn("--remote-control=Home", argv)

    @mock.patch.object(P, "load", return_value={"claude": {"config_dir": "/x"}})
    def test_home_main_chat_is_full_in_47(self, _prof):
        home = self.r.base / "_home"
        argv, env = L.build_home_command(home, "Home", "agent", base_env={"PATH": "/usr/bin", "HOME": "/home/u"})
        self.assertIn("--tools=Bash,Read", argv)
        self.assertEqual(env["AGENT_BROWSER_SESSION"], "ak-home-main")      # Home's own Ardia tabs
        self.assertEqual(env["AGENT_BROWSER_IDLE_TIMEOUT_MS"], "180000")
        ownerstate.set_mode47(None, True)
        argv, _ = L.build_home_command(home, "Home", "agent", base_env={"PATH": "/usr/bin", "HOME": "/home/u"})
        self.assertNotIn("--tools=Bash,Read", argv)
        self.assertNotIn("--strict-mcp-config", argv)
        self.assertNotIn("--chrome", argv)                  # browser work goes through Ardia

    def test_run_token_reaches_new_panes(self):
        self.assertEqual(L.mode47_env(), {})
        os.environ["AGENTRYKIT_47"] = "t"
        self.assertIn("AGENTRYKIT_47=t", L.window_env(self.root, self.state))

    def test_no_idle_close_in_47(self):
        from agentrykit import home_tick as HT
        self.assertFalse(HT._mode47(self.root))
        ownerstate.set_mode47(self.root, True)
        self.assertTrue(HT._mode47(self.root))
        with mock.patch.object(HT, "_idle_close_min", return_value=120.0), \
                mock.patch.object(HT.R, "home_value", side_effect=lambda k: {"idle_close_47": 0}[k]):
            self.assertEqual(HT._close_min(self.root), 0)
        with mock.patch.object(HT, "_idle_close_min", return_value=120.0), \
                mock.patch.object(HT.R, "home_value", side_effect=lambda k: {"idle_close_47": 1}[k]):
            self.assertEqual(HT._close_min(self.root), 120.0)       # these are closed too

    def test_cli_flag_is_the_owners(self):
        from agentrykit.cli import main
        err = io.StringIO()
        with mock.patch.object(owner, "refusal", return_value="not here"), contextlib.redirect_stderr(err):
            self.assertEqual(main(["--47"]), 2)
        self.assertIn("not here", err.getvalue())
        self.assertNotIn("AGENTRYKIT_47", os.environ)


if __name__ == "__main__":
    unittest.main()
