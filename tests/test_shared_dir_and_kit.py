"""The shared Claude config dir and the agent copy of the kit (strict tier).

Plans run against test_strict_setup.FakeHost (nothing here runs sudo); the dir checks read a real temp dir
and a faked getfacl."""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import strict_setup as S
from test_strict_setup import CDIR, OWNER, FakeHost, plan, run_all

PROTECTED_EXAMPLES = ("settings.json", "CLAUDE.md", ".mcp.json", "hooks")


class SharedDirPlanTest(unittest.TestCase):
    """The shared config dir is read-and-refresh only for the agents."""

    def test_run_something_files_get_no_group_write(self):
        h = FakeHost()
        for n in ("settings.json", "CLAUDE.md", ".mcp.json"):
            h.stats[f"{CDIR}/{n}"] = (OWNER, OWNER, 0o664)
        h.stats[f"{CDIR}/hooks"] = (OWNER, OWNER, 0o775)
        steps = run_all(h)
        for n in PROTECTED_EXAMPLES:
            p = f"{CDIR}/{n}"
            self.assertNotIn(p, h.acl, n)                                     # ACLs stripped (-b)
            self.assertEqual(h.stat(p)[2] & 0o022, 0, n)                      # no group/other write
        self.assertIn("group:ak-agents:rwx", h.acl[CDIR])                     # the dir itself stays shared
        # protected dirs Claude might create later exist up front, owner-made, so an agent cannot make them
        made = [c[-1] for s in steps for c in s.cmds if c[0] == "mkdir"]
        for n in ("commands", "agents", "skills", "plugins"):
            self.assertIn(f"{CDIR}/{n}", made)
        self.assertEqual(plan(h), [])                                         # and a second run is clean

    def test_a_group_writable_protected_file_is_put_back(self):
        h = FakeHost()
        run_all(h)
        h.stats[f"{CDIR}/settings.json"] = (OWNER, OWNER, 0o664)
        h.acl[f"{CDIR}/settings.json"] = {"group:ak-agents:rw-"}
        steps = plan(h)
        self.assertTrue(any("settings.json" in s.what for s in steps))

    def test_fix_flag_is_accepted(self):
        from agentrykit.cli import build_parser
        a = build_parser().parse_args(["strict", "setup", "--fix", "--dry-run"])
        self.assertTrue(a.fix)
        a = build_parser().parse_args(["strict", "setup", "--update"])
        self.assertTrue(a.update)


class AgentKitCopyTest(unittest.TestCase):
    """The agents run a root-owned copy of the kit under /opt/agentrykit/agent."""

    def test_fresh_machine_installs_the_copy_the_entry_runs(self):
        h = FakeHost()
        steps = run_all(h)
        kit = next(s for s in steps if "agent copy of the kit" in s.what)
        flat = [" ".join(c) for c in kit.cmds]
        self.assertTrue(any(c.startswith("sudo chown -R root:root") for c in flat), flat)
        self.assertEqual(h.read(S.KIT_STAMP), S.kit_hash())
        self.assertEqual(h.stat(S.AGENT_KIT), ("root", "root", 0o755))
        self.assertIn("/usr/bin/python3", h.read(S.AGENT_KIT))
        self.assertIn(S.AGENT_LIB, h.read(S.AGENT_KIT))
        self.assertFalse(any("agent copy" in s.what for s in plan(h)))       # up to date: nothing

    def test_a_changed_kit_is_copied_again(self):
        h = FakeHost()
        run_all(h)
        h.files[S.KIT_STAMP] = "old\n"
        self.assertTrue(any("agent copy" in s.what for s in plan(h)))

    def test_update_only_refreshes_the_copy(self):
        steps = plan(FakeHost(), only_kit=True)
        self.assertTrue(steps)
        self.assertTrue(all("agent copy" in s.what or "claude for the agents" in s.what for s in steps), steps)

    def test_claude_binary_copied_for_the_agents(self):
        h = FakeHost()
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d)
        (d / "claude").write_bytes(b"\x7fELF fake")
        steps = run_all(h, claude_bin=str(d / "claude"))
        step = next(s for s in steps if "claude for the agents" in s.what)
        self.assertIn(["sudo", "install", "-o", "root", "-g", "root", "-m", "0755", str(d / "claude"),
                       S.AGENT_CLAUDE], step.cmds)
        self.assertFalse(any("claude for the agents" in s.what for s in plan(h, claude_bin=str(d / "claude"))))

    def test_entry_names_the_owner_from_sudo_and_stops_autoupdate(self):
        t = S.entry_text(S.AGENT, S.AGENT_HOME, "agent")
        self.assertIn('AK_OWNER="${SUDO_USER:-}"', t)
        self.assertIn("DISABLE_AUTOUPDATER=1", t)


class FakeAcl:
    """getfacl answers from a dict; nothing else is expected."""

    def __init__(self, acl):
        self.acl = acl

    def run(self, cmd, capture=False, input=None):
        assert cmd[0] == "getfacl", cmd
        return subprocess.CompletedProcess(cmd, 0, "\n".join(sorted(self.acl.get(cmd[-1], ()))), "")


class SharedDirProblemsTest(unittest.TestCase):
    """What `ak doctor` and akd check on the shared config dir."""

    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.d)
        os.chmod(self.d, 0o700)
        (self.d / "settings.json").write_text("{}")
        os.chmod(self.d / "settings.json", 0o644)
        (self.d / ".credentials.json").write_text("{}")
        os.chmod(self.d / ".credentials.json", 0o660)
        (self.d / "projects").mkdir()
        self.acl = {str(self.d): {"group:ak-agents:rwx", "default:group:ak-agents:rwx"},
                    str(self.d / ".credentials.json"): {"group:ak-agents:rw-"}}

    def problems(self, procs=()):
        return S.shared_dir_problems(str(self.d), os.getuid(), FakeAcl(self.acl), procs=lambda: list(procs))

    def test_clean_dir_passes(self):
        self.assertEqual(self.problems(), [])

    def test_group_write_on_a_protected_file_named_with_its_fix(self):
        os.chmod(self.d / "settings.json", 0o664)
        out = self.problems()
        self.assertEqual(len(out), 1)
        self.assertIn("settings.json", out[0][0])
        self.assertIn("ak strict setup --fix", out[0][2])

    def test_acl_write_on_hooks_dir(self):
        (self.d / "hooks").mkdir(mode=0o755)
        self.acl[str(self.d / "hooks")] = {"group:ak-agents:rwx"}
        self.assertIn("hooks", self.problems()[0][0])

    def test_symlink_out_of_the_dir(self):
        (self.d / "projects" / "x").symlink_to("/etc/passwd")
        self.assertIn("points outside", self.problems()[0][1])

    def test_token_unreadable_or_world_readable(self):
        self.acl.pop(str(self.d / ".credentials.json"))
        os.chmod(self.d / ".credentials.json", 0o600)
        self.assertIn("not readable", self.problems()[0][1])
        os.chmod(self.d / ".credentials.json", 0o664)
        self.assertTrue(any("world" in p[1] for p in self.problems()))

    def test_default_acl_missing(self):
        self.acl[str(self.d)] = {"group:ak-agents:rwx"}
        self.assertIn("default", self.problems()[0][1])

    def test_owner_claude_session_on_the_shared_dir(self):
        out = self.problems(procs=[(4242, str(self.d))])
        self.assertIn("4242", out[0][1])
        self.assertEqual(self.problems(procs=[(4242, "/elsewhere")]), [])

    def test_dir_not_owned_by_the_owner(self):
        out = S.shared_dir_problems(str(self.d), os.getuid() + 1, FakeAcl(self.acl), procs=lambda: [])
        self.assertIn("owned by", out[0][1])

    def test_doctor_lists_shared_dir_rows(self):
        from agentrykit import doctor as D
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        os.chmod(self.d / "settings.json", 0o666)
        doc = D.Doctor(root, None)
        h = FakeHost()
        h.files["/etc/passwd"] += "ak-agent:x:991:990::/var/lib/agentrykit-agent:/usr/sbin/nologin\n"
        real = S.shared_dir_problems
        with mock.patch.object(D.sys, "platform", "linux"), \
                mock.patch.object(S, "default_claude_dirs", return_value=[str(self.d)]), \
                mock.patch.object(S, "plan", return_value=[]), \
                mock.patch.object(S, "shared_dir_problems",
                                  lambda d, uid, host, **kw: real(d, uid, FakeAcl(self.acl), procs=lambda: [])):
            doc.check_strict(h)
        rows = [c for c in doc.checks if c.name == "shared dir"]
        self.assertEqual(rows[0].status, "fail")
        self.assertIn("settings.json", rows[0].detail)


if __name__ == "__main__":
    unittest.main()
