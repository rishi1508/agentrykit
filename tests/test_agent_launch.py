"""Chats launched as `ak-agent` (the strict tier).

The cockpit starts a pane as `sudo -n -u ak-agent <entry>` with nothing else on its command line; the entry
finds its launch in akd by being under that pane (no launch id on argv), and execs claude with a fixed
environment. Peer credentials and the process table are faked; the two-uid run is the boundary harness's (13)."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import agent_entry as E
from agentrykit import akd
from agentrykit import launch as L
from test_akd import AGENT, GATE, OWNER, FakeProcs
from test_launch import cfg

ARGV = ["claude", "--agent", "agentrykit-developer", "-n", "p Developer · T-7", "hello"]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = akd.LaunchStore(Path(self.tmp.name) / "launches")
        # 1 init; 50 the pane (sudo, as the owner); 60 sudo's pty monitor; 100 the entry -> claude; 200 its bash
        # 900 an agent process outside every pane (setsid / nohup)
        self.procs = FakeProcs({1: (0, "1"), 50: (1, "40"), 60: (50, "41"), 100: (60, "42"), 200: (100, "43"),
                                900: (1, "90")})
        self.bad_dirs: dict[str, str] = {}
        self.broker = akd.Broker(store=self.store, owner_uid=OWNER, agent_uid=AGENT, gate_uid=GATE,
                                 proc_info=self.procs.info,
                                 dir_check=lambda d: [(d, self.bad_dirs[d], "fix")] if d in self.bad_dirs else [])

    def ask(self, pid, uid, **req) -> dict:
        return json.loads(self.broker.handle_line(akd.Peer(pid=pid, uid=uid), json.dumps({"v": 1, **req}).encode()))

    def create(self, **over) -> dict:
        req = dict(op="launch.create", role="developer", ticket="T-7", number="1", project="p", argv=ARGV,
                   cwd="/clones/T-7", config_dir="/home/o/.claude-agents",
                   env={"AGENTRYKIT_NAME": "p Developer · T-7", "AGENTRYKIT_ROLE": "developer"})
        req.update(over)
        r = self.ask(900, OWNER, **req)
        self.assertTrue(r["ok"], r)
        return r["launch"]


class AkdLaunchTest(Base):
    def test_entry_binds_by_being_under_its_pane(self):
        rec = self.create()
        self.assertTrue(self.ask(900, OWNER, op="launch.attach", id=rec["id"], pane_pid=50)["ok"])
        r = self.ask(100, AGENT, op="launch.get")                 # no id: akd finds it from the pane
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["launch"]["argv"], ARGV)
        self.assertEqual(r["launch"]["config_dir"], "/home/o/.claude-agents")
        who = self.ask(200, AGENT, op="whoami")                   # claude's own tools are that launch now
        self.assertEqual((who["kind"], who["role"], who["ticket"]), ("agent", "developer", "T-7"))

    def test_a_process_outside_the_pane_cannot_take_the_launch(self):
        rec = self.create()
        self.ask(900, OWNER, op="launch.attach", id=rec["id"], pane_pid=50)
        r = self.ask(900, AGENT, op="launch.get")
        self.assertFalse(r["ok"])
        r = self.ask(900, AGENT, op="launch.get", id=rec["id"])  # even with the id (read off a process list)
        self.assertFalse(r["ok"])
        self.assertIn("pane", r["why"])
        self.assertTrue(self.ask(100, AGENT, op="launch.get")["ok"])   # the real entry still gets it

    def test_a_reused_pane_pid_is_not_the_pane(self):
        rec = self.create()
        self.ask(900, OWNER, op="launch.attach", id=rec["id"], pane_pid=50)
        self.procs.table[50] = (1, "77")                            # pid 50 died and came back as something else
        self.assertFalse(self.ask(100, AGENT, op="launch.get")["ok"])

    def test_attach_is_owner_only_and_once(self):
        rec = self.create()
        self.assertFalse(self.ask(100, AGENT, op="launch.attach", id=rec["id"], pane_pid=60)["ok"])
        self.assertTrue(self.ask(900, OWNER, op="launch.attach", id=rec["id"], pane_pid=50)["ok"])
        self.assertFalse(self.ask(900, OWNER, op="launch.attach", id=rec["id"], pane_pid=50)["ok"])
        self.assertFalse(self.ask(900, OWNER, op="launch.attach", id=rec["id"], pane_pid=4040)["ok"])

    def test_the_command_is_checked(self):
        for bad in (dict(argv=["bash", "-c", "x"]), dict(argv="claude"), dict(argv=["claude", 3]),
                    dict(cwd="relative"), dict(config_dir="rel"), dict(env={"LD_PRELOAD": "/x.so"}),
                    dict(env={"AGENTRYKIT_NAME": 5})):
            req = dict(op="launch.create", role="developer", ticket="T-7", argv=ARGV, cwd="/c",
                       config_dir="/home/o/.claude-agents", env={})
            req.update(bad)
            self.assertFalse(self.ask(900, OWNER, **req)["ok"], bad)

    def test_no_chat_starts_on_a_shared_dir_that_fails_its_check(self):
        self.bad_dirs["/home/o/.claude-agents"] = "group or others can write it"
        r = self.ask(900, OWNER, op="launch.create", role="developer", ticket="T-7", argv=ARGV, cwd="/c",
                     config_dir="/home/o/.claude-agents", env={})
        self.assertFalse(r["ok"])
        self.assertIn("group or others can write it", r["why"])

    def test_dir_check_is_cached_for_an_hour(self):
        calls = []
        b = akd.Broker(store=self.store, owner_uid=OWNER, agent_uid=AGENT, gate_uid=GATE, proc_info=self.procs.info,
                       dir_check=lambda d: calls.append(d) or [])
        now = [1000.0]
        with mock.patch.object(akd.time, "monotonic", lambda: now[0]):
            b.dir_ok("/s")
            b.dir_ok("/s")
            now[0] += 3601
            b.dir_ok("/s")
        self.assertEqual(calls, ["/s", "/s"])


class FakeAkd:
    def __init__(self, answers):
        self.answers, self.reqs = list(answers), []

    def __call__(self, req, path=None, timeout=30.0):
        self.reqs.append((req, path))
        a = self.answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return a


LAUNCH = {"id": "ab" * 16, "role": "developer", "ticket": "T-7", "argv": ARGV, "cwd": "/clones/T-7",
          "config_dir": "/home/o/.claude-agents",
          "env": {"AGENTRYKIT_NAME": "p Developer · T-7", "LD_PRELOAD": "/evil.so", "AGENTRYKIT_AKD_SOCK": "/x"}}


class EntryTest(unittest.TestCase):
    def run_entry(self, answers, environ=None, agent=True):
        fake = FakeAkd(answers)
        execd, cwd = [], []
        env = environ or {"HOME": "/var/lib/agentrykit-agent", "USER": "ak-agent", "LOGNAME": "ak-agent",
                          "LANG": "C.UTF-8", "TERM": "xterm", "PATH": "/opt/agentrykit/agent/bin:/usr/bin",
                          "DISABLE_AUTOUPDATER": "1", "AK_OWNER": "robin", "SSH_AUTH_SOCK": "/tmp/owner-agent"}
        rc = E.main(["agent"], request=fake, execvpe=lambda f, a, e: execd.append((f, a, e)) or 0,
                    chdir=cwd.append, sleep=lambda s: None, environ=env, is_agent=lambda: agent, deadline=3)
        return rc, fake, execd, cwd

    def test_execs_claude_with_a_fixed_environment(self):
        rc, fake, execd, cwd = self.run_entry([{"ok": True, "launch": LAUNCH}])
        self.assertEqual(rc, 0)
        self.assertEqual(fake.reqs[0][0], {"op": "launch.get"})                    # no id anywhere
        self.assertEqual(fake.reqs[0][1], Path("/var/lib/agentrykit/robin/akd.sock"))
        f, argv, env = execd[0]
        self.assertEqual((f, argv), ("claude", ARGV))
        self.assertEqual(cwd, ["/clones/T-7"])
        self.assertEqual(env["CLAUDE_CONFIG_DIR"], "/home/o/.claude-agents")
        self.assertEqual(env["AGENTRYKIT_AKD_SOCK"], "/var/lib/agentrykit/robin/akd.sock")
        self.assertEqual(env["AGENTRYKIT_NAME"], "p Developer · T-7")
        self.assertNotIn("LD_PRELOAD", env)                                          # display names only
        self.assertNotIn("SSH_AUTH_SOCK", env)                                       # nothing else inherited
        self.assertEqual(set(env) - {"CLAUDE_CONFIG_DIR", "AGENTRYKIT_AKD_SOCK", "AGENTRYKIT_NAME"},
                         {"HOME", "USER", "LOGNAME", "LANG", "TERM", "PATH", "DISABLE_AUTOUPDATER"})

    def test_waits_for_the_owner_to_attach_the_pane(self):
        no = {"ok": False, "why": "no launch above this process"}
        rc, fake, execd, _ = self.run_entry([no, no, {"ok": True, "launch": LAUNCH}])
        self.assertEqual(rc, 0)
        self.assertEqual(len(fake.reqs), 3)

    def test_gives_up_without_a_launch(self):
        no = {"ok": False, "why": "no launch above this process"}
        rc, fake, execd, _ = self.run_entry([no] * 100)
        self.assertNotEqual(rc, 0)
        self.assertEqual(execd, [])

    def test_akd_down_or_refusing_execs_nothing(self):
        for a in (akd.AkdDown("akd is not running"), {"ok": False, "why": "launch already bound"}):
            rc, _, execd, _ = self.run_entry([a])
            self.assertNotEqual(rc, 0)
            self.assertEqual(execd, [])

    def test_only_the_agent_user_and_a_sane_owner(self):
        self.assertNotEqual(self.run_entry([], agent=False)[0], 0)
        env = {"AK_OWNER": "../../tmp/x", "PATH": "/usr/bin"}
        self.assertNotEqual(self.run_entry([], environ=env)[0], 0)

    def test_a_launch_that_is_not_claude_is_refused(self):
        bad = dict(LAUNCH, argv=["sh", "-c", "id"])
        rc, _, execd, _ = self.run_entry([{"ok": True, "launch": bad}])
        self.assertNotEqual(rc, 0)
        self.assertEqual(execd, [])


class CockpitStrictTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "repo"
        self.state = Path(self.tmp.name) / "state"
        self.root.mkdir()
        self.cfg = cfg(claude={"config_dir": "/home/o/.claude-agents"})

    def start(self, answers):
        fake = FakeAkd(answers)
        calls = []

        def tmux(*args, check=True):
            calls.append(args)
            return "%9\n" if args[0] == "new-window" else ("4321\n" if args[0] == "display-message" else "")
        with mock.patch.object(L, "strict_tier", return_value=True), mock.patch.object(L, "tmux", tmux), \
                mock.patch.object(L, "ensure_session"), mock.patch.object(L.B, "kit_state_dir", return_value=self.state), \
                mock.patch.object(akd, "request", fake), \
                mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": "/home/o/.claude-agents"}):
            pane = L.start_in_cockpit(self.root, self.cfg, "developer", ticket="T-7")
        return pane, fake, calls

    def test_pane_runs_only_sudo_and_the_entry(self):
        pane, fake, calls = self.start([{"ok": True, "launch": {"id": "cd" * 16}}, {"ok": True}])
        self.assertEqual(pane, "%9")
        win = next(c for c in calls if c[0] == "new-window")
        self.assertEqual(list(win[-5:]), ["sudo", "-n", "-u", "ak-agent", "/opt/agentrykit/libexec/ak-agent-entry"])
        self.assertNotIn("-e", win)                               # no owner env, no launch id, no owner shell
        create, attach = fake.reqs[0][0], fake.reqs[1][0]
        self.assertEqual(create["op"], "launch.create")
        self.assertEqual((create["role"], create["ticket"]), ("developer", "T-7"))
        self.assertEqual(create["config_dir"], "/home/o/.claude-agents")
        self.assertEqual(create["argv"][0], "claude")
        for mcp in (a for a in create["argv"] if a.startswith("--mcp-config=")):   # none: no role servers
            json.loads(mcp.split("=", 1)[1])                      # inline: the agent cannot read the owner's state
        self.assertTrue(set(create["env"]) <= {"AGENTRYKIT_NAME", "AGENTRYKIT_ROLE", "AGENTRYKIT_TICKET"})
        self.assertEqual(attach, {"op": "launch.attach", "id": "cd" * 16, "pane_pid": 4321})

    def test_akd_refusal_opens_no_window(self):
        with self.assertRaises(L.LaunchError) as e:
            self.start([{"ok": False, "why": "Claude config dir /home/o/.claude-agents: group or others can write it"}])
        self.assertIn("group or others", str(e.exception))

    def test_failed_attach_closes_the_window(self):
        with self.assertRaises(L.LaunchError):
            pane, fake, calls = self.start([{"ok": True, "launch": {"id": "cd" * 16}}, {"ok": False, "why": "x"}])


class OwnerPaneOnSharedDirTest(unittest.TestCase):
    """the owner never runs a chat on a config dir the agents can write."""

    def test_refused_when_shared(self):
        with mock.patch.object(L, "shared_with_agents", return_value=True):
            self.assertIn("shared with the agents", L.owner_pane_refusal("/home/o/.claude-agents"))
        with mock.patch.object(L, "shared_with_agents", return_value=False):
            self.assertEqual(L.owner_pane_refusal("/home/o/.claude-agents"), "")

    def test_start_in_cockpit_refuses_an_owner_pane_on_a_shared_dir(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        with mock.patch.object(L, "strict_tier", return_value=False), \
                mock.patch.object(L, "shared_with_agents", return_value=True), \
                mock.patch.object(L, "tmux") as tm, mock.patch.object(L, "ensure_session"), \
                mock.patch.object(L.B, "kit_state_dir", return_value=root / "state"):
            with self.assertRaises(L.LaunchError):
                L.start_in_cockpit(root, cfg(claude={"config_dir": "/home/o/.claude-agents"}), "developer", ticket="T-7",
                                   account="/home/o/.claude-agents")
        tm.assert_not_called()


class MainHookTest(unittest.TestCase):
    def test_entry_is_reached_without_the_cli(self):
        src = (Path(E.__file__).parent / "__main__.py").read_text()
        self.assertIn('["_entry"]', src)


if __name__ == "__main__":
    unittest.main()
