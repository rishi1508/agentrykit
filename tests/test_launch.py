import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import board as B
from agentrykit import cockpit as C
from agentrykit import launch as L
from agentrykit._ccommon import load_config


def cfg(**over):
    from agentrykit import config as C
    d = C.default_tree()
    d["project"]["name"] = "acme-app"
    d["claude"]["config_dir"] = "/x"   # every chat needs a login chosen for it
    return B.normalise(B._merge(d, over))


def flag(argv, name):
    """Value of `name=value` in argv, or None."""
    return next((a.split("=", 1)[1] for a in argv if a.startswith(name + "=")), None)


_FAKE_CHAT = """import os, signal, sys, tty
signal.alarm(30)
tty.setraw(0)
draft, sent = (sys.argv[1] if len(sys.argv) > 1 else ""), []
def draw():
    lines = [f"sent: {x}" for x in sent] + ["RULE", "\u276f " + draft, "RULE", "  bypass permissions on"]
    os.write(1, ("\\x1b[H\\x1b[2J" + "\\r\\n".join(lines) + "\\r\\n").encode())
draw()
while True:
    for ch in os.read(0, 1024).decode(errors="replace"):
        if ch == "\\r":
            sent.append(draft)
            draft = ""
        elif ch == "\\x7f":
            draft = draft[:-1]
        else:
            draft += ch
    draw()
"""


class BuildCommandTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "repo"
        self.state = Path(self.tmp.name) / "state"
        self.root.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def build(self, c=None, role="developer", **kw):
        env = {"PATH": "/usr/bin", "CLAUDECODE": "1", "CLAUDE_CODE_ENTRYPOINT": "cli", "CLAUDE_CONFIG_DIR": "/x",
               "HOME": "/home/u"}
        return L.build_command(self.root, c or cfg(), self.state, role, base_env=env, **kw)

    def test_lean_flags(self):
        argv, env = self.build(ticket="T-3", message="PACKET")
        self.assertEqual(argv[0], "claude")
        self.assertNotIn("--disable-slash-commands", argv)  # slash commands on for every role
        self.assertNotIn("--chrome", argv)                  # no chat gets Claude in Chrome
        self.assertNotIn("--strict-mcp-config", argv)     # connectors on by default
        self.assertEqual(argv[argv.index("--agent") + 1], "agentrykit-developer")
        self.assertEqual(argv[argv.index("--autocompact") + 1], "150k")
        self.assertEqual(argv[argv.index("-n") + 1], "acme-app Developer · T-3")
        self.assertEqual(argv[-1], "PACKET")
        self.assertIsNone(flag(argv, "--mcp-config"))     # an empty config would hide the connectors
        # no guard installed -> accept edits, never skip
        self.assertNotIn("--dangerously-skip-permissions", argv)
        self.assertIn("acceptEdits", argv)
        agent = (self.root / ".claude" / "agents" / "agentrykit-developer.md").read_text()
        self.assertIn("model: opus", agent)
        self.assertIn("effort: medium", agent)

    def test_no_chat_without_an_autocompact_limit(self):
        """An empty, broken or too large setting still starts the chat with a limit, 400k at most."""
        for value, want in (("", "150k"), ("lots", "150k"), ("300k", "300k"), ("200000", "200k"),
                            ("1000k", "400k"), ("50k", "100k")):
            c = cfg()
            c["roles"]["developer"]["autocompact"] = value
            argv, _ = self.build(c)
            self.assertEqual(argv[argv.index("--autocompact") + 1], want, value)

    def test_connectors_on_by_default_role_servers_kept(self):
        """A default launch keeps the account's claude.ai connectors (no --strict-mcp-config) and still
        passes the role's own MCP servers; --tools lists built-ins only, so mcp__claude_ai_* are not filtered."""
        (self.root / ".agentrykit").mkdir()
        (self.root / ".agentrykit" / "mcp.json").write_text(json.dumps({"mcpServers": {"db": {"command": "db-mcp"}}}))
        for c in (cfg(roles={"developer": {"mcp": ["db"]}}),
                  cfg(roles={"developer": {"mcp": ["db"]}}, launch={"strict_mcp": False})):
            argv, _ = self.build(c, ticket="T-3")
            self.assertNotIn("--strict-mcp-config", argv)
            self.assertEqual(json.loads(Path(flag(argv, "--mcp-config")).read_text()),
                             {"mcpServers": {"db": {"command": "db-mcp"}}})
            self.assertFalse(any("mcp__" in a for a in argv if a.startswith("--tools")))

    def settings_of(self, argv):
        return json.loads(argv[argv.index("--settings") + 1]) if "--settings" in argv else {}

    def test_owner_mcp_approvals_carried_and_undecided_disabled(self):
        """Under --setting-sources project the account's settings.json (which holds the owner's
        enabledMcpjsonServers) is not read, so every chat stopped on "New MCP server found". The owner's lists
        come in through --settings; a server the owner never decided on is disabled, never approved."""
        acct = Path(self.tmp.name) / "acct"
        acct.mkdir()
        (acct / "settings.json").write_text(json.dumps({"enabledMcpjsonServers": ["crash"],
                                                        "disabledMcpjsonServers": ["noisy"]}))
        (self.root / ".mcp.json").write_text(json.dumps({"mcpServers": {"crash": {}, "noisy": {}, "newone": {}}}))
        argv, _ = self.build(cfg(claude={"config_dir": str(acct)}), ticket="T-3", account=str(acct))
        self.assertEqual(argv[argv.index("--setting-sources") + 1], "project")
        s = self.settings_of(argv)
        self.assertEqual(s["enabledMcpjsonServers"], ["crash"])
        self.assertEqual(s["disabledMcpjsonServers"], ["noisy", "newone"])
        self.assertNotIn("enableAllProjectMcpServers", s)
        self.assertLess(argv.index("--settings"), len(argv) - 1)     # never after the message

    def test_owner_mcp_approvals_local_file_and_allow_all(self):
        acct = Path(self.tmp.name) / "acct"
        acct.mkdir()
        (acct / "settings.json").write_text(json.dumps({"enableAllProjectMcpServers": True}))
        (self.root / ".claude").mkdir()
        (self.root / ".claude" / "settings.local.json").write_text(json.dumps({"enabledMcpjsonServers": ["a"]}))
        (self.root / ".mcp.json").write_text(json.dumps({"mcpServers": {"a": {}, "b": {}}}))
        s = self.settings_of(self.build(cfg(claude={"config_dir": str(acct)}), ticket="T-3", account=str(acct))[0])
        self.assertEqual(s["enabledMcpjsonServers"], ["a"])
        self.assertIs(s["enableAllProjectMcpServers"], True)
        self.assertNotIn("disabledMcpjsonServers", s)           # allow-all: nothing undecided to switch off

    def test_owner_mcp_approvals_untouched_when_sources_read_them(self):
        acct = Path(self.tmp.name) / "acct"
        acct.mkdir()
        (self.root / ".mcp.json").write_text(json.dumps({"mcpServers": {"x": {}}}))
        for c in (cfg(launch={"setting_sources": ""}, claude={"config_dir": str(acct)}),
                  cfg(launch={"setting_sources": "user,project,local"}, claude={"config_dir": str(acct)})):
            s = self.settings_of(self.build(c, ticket="T-3", account=str(acct))[0])
            self.assertFalse(set(s) & set(L.MCP_APPROVAL_KEYS))
        # no .mcp.json and no decisions: nothing added
        (self.root / ".mcp.json").unlink()
        self.assertFalse(set(self.settings_of(self.build(cfg(claude={"config_dir": str(acct)}), ticket="T-3", account=str(acct))[0])) & set(L.MCP_APPROVAL_KEYS))

    def test_connectors_false_launches_without_them_even_with_no_servers(self):
        argv, _ = self.build(cfg(roles={"developer": {"connectors": False}}), ticket="T-3")
        self.assertIn("--strict-mcp-config", argv)
        self.assertEqual(json.loads(Path(flag(argv, "--mcp-config")).read_text()), {"mcpServers": {}})

    def test_connectors_false_launches_without_them(self):
        (self.root / ".agentrykit").mkdir()
        (self.root / ".agentrykit" / "mcp.json").write_text(json.dumps({"mcpServers": {"db": {"command": "db-mcp"}}}))
        c = cfg(roles={"developer": {"mcp": ["db"], "connectors": False}})
        argv, _ = self.build(c, ticket="T-3")
        self.assertIn("--strict-mcp-config", argv)
        self.assertEqual(json.loads(Path(flag(argv, "--mcp-config")).read_text()),
                         {"mcpServers": {"db": {"command": "db-mcp"}}})
        argv, _ = self.build(c, role="reviewer", ticket="T-4")
        self.assertNotIn("--strict-mcp-config", argv)       # the opt-out is per role, no global lock
        self.assertFalse(L.connectors_on(c, "developer"))
        self.assertTrue(L.connectors_on(c, "lead"))

    def test_env_is_clean(self):
        _, env = self.build(ticket="T-3")
        self.assertNotIn("CLAUDECODE", env)
        self.assertNotIn("CLAUDE_CODE_ENTRYPOINT", env)
        self.assertEqual(env["CLAUDE_CONFIG_DIR"], "/x")  # the configured login
        self.assertEqual(env["AGENTRYKIT_ACCOUNT"], "/x")   # the chosen login is always recorded
        self.assertEqual(env["AGENTRYKIT_TICKET"], "T-3")
        self.assertEqual(env["PATH"], f"{self.state / 'bin'}:/usr/bin")  # the ak shim comes first
        _, env = self.build(cfg(claude={"config_dir": "~/.claude-agents"}), ticket="T-3")
        self.assertEqual(env["CLAUDE_CONFIG_DIR"], str(Path("~/.claude-agents").expanduser()))
        self.assertEqual(env["AGENTRYKIT_ACCOUNT"], env["CLAUDE_CONFIG_DIR"])

    def test_shim_runs_the_kit_without_pythonpath(self):
        self.build(ticket="T-3")
        ak = self.state / "bin" / "ak"
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        r = subprocess.run([str(ak), "--help"], capture_output=True, text=True, cwd=self.tmp.name, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("launch", r.stdout)
        self.assertEqual(L.with_shim(f"/usr/bin:{self.state / 'bin'}", self.state / "bin"), f"{self.state / 'bin'}:/usr/bin")

    def test_window_env_carries_path_and_account(self):
        saved = os.environ.get("CLAUDE_CONFIG_DIR")
        os.environ["CLAUDE_CONFIG_DIR"] = "/caller/acct"
        try:
            e = L.window_env(self.root, self.state)
            self.assertIn("CLAUDE_CONFIG_DIR=/caller/acct", e)
            self.assertIn(f"CLAUDE_CONFIG_DIR={Path('~/.b').expanduser()}", L.window_env(self.root, self.state, "~/.b"))
        finally:
            os.environ.pop("CLAUDE_CONFIG_DIR") if saved is None else os.environ.__setitem__("CLAUDE_CONFIG_DIR", saved)
        path = [x for x in e if x.startswith("PATH=")]
        self.assertEqual(len(path), 1)
        self.assertTrue(path[0].startswith(f"PATH={self.state / 'bin'}:"))
        self.assertEqual(e.count("-e") * 2, len(e))

    def test_agent_file_in_cwd_and_git_excluded(self):
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        wt = Path(self.tmp.name) / "wt"
        wt.mkdir()
        self.build(ticket="T-3", cwd=self.root)
        self.build(ticket="T-3", cwd=self.root)  # idempotent: one exclude line
        exclude = (self.root / ".git" / "info" / "exclude").read_text()
        self.assertEqual(exclude.count("agentrykit-*.md"), 1)
        out = subprocess.run(["git", "status", "--porcelain"], cwd=self.root, capture_output=True, text=True).stdout
        self.assertNotIn("agentrykit-developer", out)
        self.build(ticket="T-4", cwd=wt)  # not a repo: still written, no error
        self.assertTrue((wt / ".claude" / "agents" / "agentrykit-developer.md").is_file())

    def test_model_override_lands_in_agent_file(self):
        argv, _ = self.build(ticket="T-3", model="sonnet", effort="high")
        self.assertEqual(argv[argv.index("--model") + 1], "sonnet")
        agent = (self.root / ".claude" / "agents" / "agentrykit-developer.md").read_text()
        self.assertIn("model: sonnet", agent)
        self.assertIn("effort: high", agent)

    def test_per_role_mcp_and_skills(self):
        (self.root / ".agentrykit").mkdir()
        (self.root / ".agentrykit" / "mcp.json").write_text(json.dumps(
            {"mcpServers": {"browser": {"command": "x"}, "db": {"command": "y"}}}))
        c = cfg(mcp={"default": [], "reviewer": ["browser"]}, roles={"reviewer": {"skills": ["review"]}})
        argv, _ = self.build(c, role="reviewer")
        mcp = json.loads(Path(flag(argv, "--mcp-config")).read_text())
        self.assertEqual(list(mcp["mcpServers"]), ["browser"])
        self.assertNotIn("--disable-slash-commands", argv)
        with self.assertRaises(L.LaunchError):
            self.build(cfg(mcp={"default": ["nope"]}))

    def test_guard_enables_skip(self):
        from agentrykit import guard as G
        argv, _ = self.build()
        self.assertIn("acceptEdits", argv)                     # no guard: the safer mode
        G.install(self.root)                                    # the hook exactly as init writes it
        argv, _ = self.build()
        self.assertIn("--dangerously-skip-permissions", argv)
        # the bypass warning would stall an unattended start: acceptance rides in flag settings
        flags = json.loads(argv[argv.index("--settings") + 1])
        self.assertIs(flags.pop("skipDangerousModePermissionPrompt"), True)
        self.assertIs(flags.pop("remoteControlAtStartup"), False)   # Remote Control only on top chats and Home's
        self.assertEqual(flags.pop("statusLine"), json.loads(G.launch_settings())["statusLine"])  # usage feed
        self.assertEqual(flags,{"hooks": json.loads(G.launch_settings())["hooks"]})   # the guard rides along
        argv, _ = self.build(cfg(launch={"permission_mode": "default"}))
        self.assertNotIn("--dangerously-skip-permissions", argv)
        self.assertNotIn("acceptEdits", argv)

    def test_plugins_left_out_of_worker_chats_only(self):
        """In the chat's own --settings; without the setting nothing is said about plugins."""
        c = cfg(launch={"worker_plugins_off": ["vercel@claude-plugins-official"]})
        argv, _ = self.build(c)
        flags = json.loads(argv[argv.index("--settings") + 1])
        self.assertEqual(flags["enabledPlugins"], {"vercel@claude-plugins-official": False})
        c["roles"]["developer"]["kind"] = "solo"
        for argv in (self.build(c)[0], self.build()[0]):
            self.assertNotIn("enabledPlugins", " ".join(argv))

    def test_each_chat_has_its_own_ardia_session(self):
        """AGENT_BROWSER_SESSION keeps each chat's Ardia tabs apart (the assistant and the lead share a cwd)."""
        c = cfg(roles={"assistant": {"kind": "solo"}, "lead": {"kind": "solo"}, "developer": {}})
        got = {r: self.build(c, role=r)[1]["AGENT_BROWSER_SESSION"] for r in ("assistant", "lead", "developer")}
        worker = self.build(c, ticket="T-3")[1]["AGENT_BROWSER_SESSION"]
        self.assertEqual(got["assistant"], f"ak-{self.state.name}-assistant")
        self.assertEqual(worker, f"ak-{self.state.name}-developer-T-3")
        self.assertEqual(len({*got.values(), worker}), 4)
        self.assertEqual(self.build(c, role="lead")[1]["AGENT_BROWSER_SESSION"], got["lead"])     # stable
        self.assertEqual(L.browser_session("ak", "a b/c", "x:y"), "ak-a-b-c-x-y")
        self.assertEqual(self.build(c)[1]["AGENT_BROWSER_IDLE_TIMEOUT_MS"], "180000")     # its daemon ends in minutes
        env = {"PATH": "/usr/bin", "CLAUDE_CONFIG_DIR": "/x", "HOME": "/home/u", "AGENT_BROWSER_IDLE_TIMEOUT_MS": "5"}
        self.assertEqual(L.build_command(self.root, c, self.state, "developer", base_env=env)[1]
                         ["AGENT_BROWSER_IDLE_TIMEOUT_MS"], "5")                                    # an explicit value wins

    def test_top_chat_and_lead_are_fully_capable(self):
        """The assistant and the lead start with slash commands, connectors and every tool (no --chrome)."""
        c = cfg(roles={"assistant": {"kind": "solo"}, "lead": {"kind": "solo"}, "developer": {}})
        for role in ("assistant", "lead"):
            argv, env = self.build(c, role=role)
            self.assertNotIn("--disable-slash-commands", argv, role)
            self.assertNotIn("--strict-mcp-config", argv, role)
            self.assertIsNone(flag(argv, "--mcp-config"), role)     # an empty one would drop the connectors
            self.assertNotIn("--chrome", argv, role)               # browser work goes through Ardia
            self.assertIsNone(flag(argv, "--tools"), role)          # launch.tools is for the team
            self.assertEqual(env["AGENTRYKIT_ROLE"], role)
        argv, _ = self.build(c)
        self.assertEqual(flag(argv, "--tools"), L.DEFAULT_TOOLS)    # workers stay lean
        self.assertNotIn("--disable-slash-commands", argv)          # but get slash commands too
        # each can still be turned off
        c = cfg(launch={"slash_commands": False},
                roles={"assistant": {"kind": "solo", "tools": "Bash,Read", "connectors": False}})
        argv, _ = self.build(c, role="assistant")
        self.assertIn("--disable-slash-commands", argv)
        self.assertIn("--strict-mcp-config", argv)
        self.assertEqual(flag(argv, "--tools"), "Bash,Read")
        c = cfg(roles={"developer": {"slash_commands": False}, "reviewer": {"slash_commands": False, "skills": ["r"]}})
        self.assertIn("--disable-slash-commands", self.build(c)[0])
        self.assertNotIn("--disable-slash-commands", self.build(c, role="reviewer")[0])   # skills keep them

    def test_tools_are_lean_and_never_swallow_the_message(self):
        argv, _ = self.build(ticket="T-3", message="PACKET")
        self.assertEqual(flag(argv, "--tools"), L.DEFAULT_TOOLS)
        self.assertEqual(argv[-1], "PACKET")
        # variadic flags use the `=` form, so nothing can eat the first message
        self.assertFalse({"--tools", "--mcp-config"} & set(argv))
        argv, _ = self.build(cfg(launch={"tools": "Bash, Read"}, roles={"developer": {}}))
        self.assertEqual(flag(argv, "--tools"), "Bash,Read")
        argv, _ = self.build(cfg(launch={"tools": "Bash"}, roles={"developer": {"tools": ["Read", "Edit"]}}))
        self.assertEqual(flag(argv, "--tools"), "Read,Edit")
        argv, _ = self.build(cfg(launch={"tools": "all"}))
        self.assertIsNone(flag(argv, "--tools"))

    def test_pretrust_writes_the_trust_key_once(self):
        acct = self.root / "acct"
        acct.mkdir()
        f = acct / ".claude.json"
        f.write_text(json.dumps({"numStartups": 3, "projects": {"/other": {"allowedTools": ["x"]}}}))
        f.chmod(0o640)
        env = {"CLAUDE_CONFIG_DIR": str(acct), "HOME": str(self.root)}
        self.assertTrue(L.pretrust(self.root, env))
        data = json.loads(f.read_text())
        key = os.path.realpath(self.root)
        self.assertIs(data["projects"][key]["hasTrustDialogAccepted"], True)
        self.assertEqual(data["numStartups"], 3)
        self.assertEqual(data["projects"]["/other"], {"allowedTools": ["x"]})
        self.assertEqual(f.stat().st_mode & 0o777, 0o640)
        m = f.stat().st_mtime_ns
        self.assertTrue(L.pretrust(self.root, env))  # already trusted: file untouched
        self.assertEqual(f.stat().st_mtime_ns, m)
        self.assertEqual([p.name for p in acct.iterdir()], [".claude.json"])  # no temp left behind
        f.write_text("{not json")
        self.assertFalse(L.pretrust(self.root, env))  # never clobbers a file it can't parse
        self.assertEqual(f.read_text(), "{not json")
        self.assertEqual(L.claude_config_file({"HOME": "/h"}), Path("/h/.claude.json"))

    def test_pretrust_never_writes_an_inherited_config_dir_outside_home(self):
        # A sandbox HOME with the real CLAUDE_CONFIG_DIR inherited once wrote into the real login's config.
        # Only HOME's own config, or the login the kit was told to use, gets the trust key.
        real = self.root / "real-home" / ".claude-agents"
        real.mkdir(parents=True)
        f = real / ".claude.json"
        f.write_text("{}")
        sandbox = self.root / "sandbox"
        sandbox.mkdir()
        self.assertFalse(L.pretrust(self.root, {"CLAUDE_CONFIG_DIR": str(real), "HOME": str(sandbox)}))
        self.assertEqual(f.read_text(), "{}")
        # the same folder chosen as the chat's login (claude.config_dir / --account) is written
        env = L.clean_env({"HOME": str(sandbox)}, str(real), {})
        self.assertTrue(L.pretrust(self.root, env))
        self.assertIn(os.path.realpath(self.root), json.loads(f.read_text())["projects"])
        # no CLAUDE_CONFIG_DIR: HOME's own file
        self.assertTrue(L.pretrust(self.root, {"HOME": str(sandbox)}))
        self.assertTrue((sandbox / ".claude.json").is_file())

    def test_pretrust_finishes_first_run_for_the_main_login(self):
        # ~/.claude as the agents' login: with CLAUDE_CONFIG_DIR set, Claude Code reads ~/.claude/.claude.json, which
        # never went through first run (that lives in ~/.claude.json), so the chat would sit on a welcome screen.
        (self.root / ".claude.json").write_text(json.dumps({"hasCompletedOnboarding": True,
                                                            "lastOnboardingVersion": "2.1.14"}))
        main = self.root / ".claude"
        main.mkdir()
        (main / ".claude.json").write_text(json.dumps({"userID": "u1"}))
        self.assertTrue(L.pretrust(self.root, L.clean_env({"HOME": str(self.root)}, str(main), {})))
        data = json.loads((main / ".claude.json").read_text())
        self.assertIs(data["hasCompletedOnboarding"], True)
        self.assertEqual(data["lastOnboardingVersion"], "2.1.14")
        self.assertEqual(data["userID"], "u1")
        # another folder keeps its own first-run state
        other = self.root / ".claude-agents"
        other.mkdir()
        (other / ".claude.json").write_text("{}")
        self.assertTrue(L.pretrust(self.root, L.clean_env({"HOME": str(self.root)}, str(other), {})))
        self.assertNotIn("hasCompletedOnboarding", json.loads((other / ".claude.json").read_text()))

    def test_unknown_role(self):
        with self.assertRaises(L.LaunchError):
            self.build(role="nobody")

    def test_session_name(self):
        self.assertEqual(L.session_name(cfg(project={"name": "acme app.v2"})), "agentrykit-acme-app-v2")
        self.assertNotEqual(L.session_name(cfg(project={"name": "home"})), "agentrykit-home")   # Home's own session

    def test_session_name_comes_from_the_project_key_not_the_name(self):
        from agentrykit import util
        names = []
        for parent in ("work", "personal"):                 # two projects in folders both called "app"
            root = self.root / parent / "app"
            (root / ".agentrykit").mkdir(parents=True)
            (root / ".agentrykit" / "config.toml").write_text('[project]\nname = "app"\n')
            names.append(L.session_name(B.kit_config(root)))
            self.assertEqual(names[-1], "agentrykit-" + util.project_id(root))
            self.assertEqual(L.session_name(load_config(root)), names[-1])      # the watcher's loader agrees
        self.assertNotEqual(names[0], names[1])
        home = self.root / "home"
        (home / ".agentrykit").mkdir(parents=True)
        (home / ".agentrykit" / "config.toml").write_text('[project]\nname = "home"\n')
        self.assertNotEqual(L.session_name(B.kit_config(home)), "agentrykit-home")


class RetireTargetTest(unittest.TestCase):
    def test_refuses_what_it_did_not_start(self):
        with self.assertRaises(L.LaunchError):
            L.retire_target({"pid": "123", "ticket": "", "ak_pid": "123"})
        with self.assertRaises(L.LaunchError):
            L.retire_target({"pid": "123", "ticket": "T-1", "ak_pid": "999"})
        with self.assertRaises(L.LaunchError):  # our own pid is python, not claude
            L.retire_target({"pid": str(os.getpid()), "ticket": "T-1", "ak_pid": str(os.getpid())})


@unittest.skipUnless(shutil.which("tmux"), "tmux not installed")
class TmuxStartTest(unittest.TestCase):
    def run_with(self, *results):
        runs = [subprocess.CompletedProcess([], rc, "", err) for rc, err in results]
        with mock.patch.object(L.subprocess, "run", side_effect=runs) as run, mock.patch.object(L.time, "sleep"), \
                mock.patch.object(L.shutil, "which", return_value="/usr/bin/tmux"):
            try:
                return L.tmux("new-session", "-d"), run.call_count
            except L.LaunchError as e:
                return str(e), run.call_count

    def test_a_session_started_while_the_old_server_ends_is_tried_again(self):
        gone = (1, "server exited unexpectedly\n")
        self.assertEqual(self.run_with(gone, (0, "")), ("", 2))
        self.assertEqual(self.run_with(gone, gone, gone, gone), ("tmux new-session: server exited unexpectedly", 4))
        self.assertEqual(self.run_with((1, "duplicate session: a")), ("tmux new-session: duplicate session: a", 1))


class TmuxIntegrationTest(unittest.TestCase):
    """Starts a real worker window on a private tmux server (TMUX_TMPDIR), with a fake `claude`."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.root, self.state, self.bin = base / "repo", base / "state", base / "bin"
        for d in (self.root, self.state, self.bin, base / "tmux"):
            d.mkdir()
        g = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-C", str(self.root)]
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.root)], check=True)
        (self.root / "README").write_text("x\n")
        subprocess.run(g + ["add", "README"], check=True)
        subprocess.run(g + ["commit", "-qm", "init"], check=True)
        fake = self.bin / "claude"
        fake.write_text("#!/bin/sh\necho \"$@\" > \"$AGENTRYKIT_STATE_DIR/argv.txt\"\nsleep 30\n")
        fake.chmod(0o755)
        self.saved = {k: os.environ.get(k) for k in ("TMUX", "TMUX_TMPDIR", "PATH", "AGENTRYKIT_STATE_DIR",
                                                       "AGENTRYKIT_ROOT", "TMUX_PANE")}
        os.environ.pop("TMUX", None)
        os.environ.pop("TMUX_PANE", None)
        os.environ.update(TMUX_TMPDIR=str(base / "tmux"), PATH=f"{self.bin}{os.pathsep}{os.environ['PATH']}",
                          AGENTRYKIT_STATE_DIR=str(self.state), AGENTRYKIT_ROOT=str(self.root))
        (base / "acc").mkdir()
        (self.root / ".agentrykit").mkdir()   # the pane's own `ak launch --here` reads the login from here
        (self.root / ".agentrykit" / "config.toml").write_text(f'[claude]\nconfig_dir = "{base / "acc"}"\n')
        self.cfg = cfg(project={"name": "acme-test"}, lead={"mode": "none"}, claude={"config_dir": str(base / "acc")})

    def tearDown(self):
        L.kill_private_server()
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def test_worker_window_and_cockpit(self):
        packet = self.state / "p.md"
        packet.write_text("HELLO PACKET")
        pane = L.start_in_cockpit(self.root, self.cfg, "developer", ticket="T-7", name="acme-test Developer · T-7",
                                  packet=packet)
        for _ in range(50):
            if (self.state / "argv.txt").exists():
                break
            time.sleep(0.1)
        self.assertIn("HELLO PACKET", (self.state / "argv.txt").read_text())
        w = L.running_workers(self.cfg)
        self.assertEqual([(x["pane"], x["ticket"], x["role"]) for x in w], [(pane, "T-7", "developer")])
        self.assertIn(pane, L.live_panes(self.cfg))
        did = C.up(self.root, self.cfg)
        self.assertTrue(any("shell" in d for d in did))
        self.assertIn("T-7", C.status(self.root, self.cfg))
        self.assertEqual(C.up(self.root, self.cfg), [])  # idempotent
        info = L.tmux("display-message", "-p", "-t", pane, L.SEP.join(["#{pane_pid}", "#{@ak_ticket}", "#{@ak_pid}"]))
        pid, tid, ak_pid = info.strip().split(L.SEP)
        self.assertEqual(L.retire_target({"pid": pid, "ticket": tid, "ak_pid": ak_pid}), int(pid))

    def top_cfg(self):
        return dict(self.cfg, project={"name": "acme-test", "root": str(self.root)}, lead={"mode": "chat"},
                    roles=dict(self.cfg.get("roles", {}), assistant={}))

    def test_top_pane_is_found_by_exact_window_name_or_not_at_all(self):
        from agentrykit import watcher as W
        c = self.top_cfg()
        L.ensure_session(self.root, c)                      # the cockpit with its board window, no top chat
        board = L.tmux("list-panes", "-s", "-t", f"={L.session_name(c)}", "-F", "#{pane_id}").split()
        self.assertEqual(len(board), 1)
        self.assertIsNone(W.lead_pane(c))                   # tmux 3.4 would answer "=sess:assistant.0" with the board pane
        C.up(self.root, c)
        pane = W.lead_pane(c)
        self.assertTrue(pane and pane not in board)
        cmd = L.tmux("display-message", "-p", "-t", pane, "#{pane_start_command}")
        self.assertIn("agentrykit launch assistant", cmd)   # the chat, not the board split beside it
        L.tmux("kill-pane", "-t", pane)
        self.assertIsNone(W.lead_pane(c))                   # its board split is still in the window

    def test_a_session_named_by_an_older_version_is_taken_over_only_for_its_own_folder(self):
        c = self.top_cfg()
        other = self.root.parent / "elsewhere"
        other.mkdir()
        L.tmux("new-session", "-d", "-s", "agentrykit-acme-test", "-c", str(other), "sleep", "30")
        self.assertFalse(L.has_session(c))                  # same name, another project's folder: not ours
        L.tmux("kill-session", "-t", "=agentrykit-acme-test")
        L.tmux("new-session", "-d", "-s", "agentrykit-acme-test", "-c", str(self.root), "sleep", "30")
        self.assertTrue(L.has_session(c))
        self.assertEqual(L.tmux("list-sessions", "-F", "#{session_name}").split(), [L.session_name(c)])

    def test_nothing_is_typed_over_a_draft_or_in_copy_mode(self):
        from agentrykit import watcher as W
        rule = "\u2500" * 30
        box = self.bin / "chat"
        box.write_text(f"#!{sys.executable}\n" + _FAKE_CHAT.replace("RULE", rule))   # draws what is typed; Enter sends it
        box.chmod(0o755)

        def chat(draft):
            pane = L.tmux("new-session", "-d", "-P", "-F", "#{pane_id}", str(box), draft).strip()
            for _ in range(50):
                if "bypass" in L.tmux("capture-pane", "-p", "-t", pane):
                    return pane
                time.sleep(0.1)
            self.fail("the fake chat never drew its screen")

        p = mock.patch.dict(os.environ, AGENTRYKIT_SEND_PAUSE="3")     # a busy machine draws late
        p.start()
        self.addCleanup(p.stop)
        pane = chat("tell me about T-1")
        self.assertIn("draft", W.send_problem(pane))
        self.assertFalse(W.send_exit(pane))
        self.assertFalse(W._send_tmux(pane, "[ak] hi"))
        pane = chat("")
        L.tmux("copy-mode", "-t", pane)
        self.assertIn("copy-mode", W.send_problem(pane))
        self.assertFalse(W._send_tmux(pane, "[ak] hi"))
        L.tmux("send-keys", "-t", pane, "-X", "cancel")
        self.assertTrue(W._send_tmux(pane, "[ak] hi\rthere"))
        time.sleep(0.3)
        self.assertIn("sent: [ak] hi | there", L.tmux("capture-pane", "-p", "-t", pane))

    def test_dispatch_execute_claims_launches_and_requeues(self):
        from agentrykit import dispatch as D
        b = B.Board(self.state)
        t = b.add("developer", "Add /health", scope="GET /health")
        acts = D.decide(D.gather(self.root, self.cfg, self.state))
        self.assertEqual([(a.act, a.ticket) for a in acts], [("start", t["id"])])
        self.assertEqual(D.execute(self.root, self.cfg, self.state, acts, log=lambda s: None), 1)
        t = b.get(t["id"])
        self.assertEqual(t["status"], "in-progress")
        self.assertTrue(t["claim"]["pane"].startswith("%"))
        packet = (self.state / "packets" / "T-1.md").read_text()
        # a gated role (developer) runs in its ticket's worktree, named in the packet
        wt = self.root.parent / "repo-wt" / "T-1"
        self.assertTrue(wt.is_dir())
        self.assertIn(f"Worktree: {wt}", packet)
        cwd = L.tmux("display-message", "-p", "-t", t["claim"]["pane"], "#{pane_current_path}").strip()
        self.assertEqual(Path(cwd).resolve(), wt.resolve())
        self.assertTrue((wt / ".claude" / "agents" / "agentrykit-developer.md").is_file())
        # a second pass starts nothing new
        self.assertEqual([a.act for a in D.decide(D.gather(self.root, self.cfg, self.state))], [])
        # the chat goes away -> requeued
        L.tmux("kill-pane", "-t", t["claim"]["pane"])
        acts = D.decide(D.gather(self.root, self.cfg, self.state))
        self.assertEqual([(a.act, a.ticket) for a in acts][0], ("requeue", "T-1"))


if __name__ == "__main__":
    unittest.main()
