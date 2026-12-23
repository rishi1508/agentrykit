"""`ak strict setup` against an in-memory machine: nothing here runs sudo or changes
this computer. FakeHost reads /etc/passwd etc. from a dict and applies the commands the plan emits."""
import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import strict_setup as S

OWNER = "robin"
HOME = "/home/robin"
CDIR = "/home/robin/.claude"
MOUNTS = "/dev/sda2 / ext4 rw 0 0\n/dev/sda3 /home ext4 rw 0 0\n"


class FakeHost:
    def __init__(self, mounts=MOUNTS):
        self.files = {"/etc/passwd": f"root:x:0:0:root:/root:/bin/bash\n{OWNER}:x:1000:1000::{HOME}:/bin/bash\n",
                      "/etc/group": f"root:x:0:\n{OWNER}:x:1000:\n"}
        self.stats = {HOME: (OWNER, OWNER, 0o750), CDIR: (OWNER, OWNER, 0o700)}
        self.acl: dict[str, set[str]] = {}
        self.mount_text = mounts
        self.ran: list[list[str]] = []
        self.visudo_ok = True
        self.actor = OWNER                  # who setup runs as: what a bare mkdir/install makes is theirs

    # ---- the Host interface ----
    def read(self, path):
        return self.files.get(path)

    def stat(self, path):
        return self.stats.get(path)

    def mounts(self):
        return self.mount_text

    def run(self, cmd, capture=False, input=None):
        ok = subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[0] == "getfacl":
            return subprocess.CompletedProcess(cmd, 0, "\n".join(sorted(self.acl.get(cmd[-1], ()))), "")
        self.ran.append(cmd)
        c = cmd[1:] if cmd[0] == "sudo" else cmd
        name, args = c[0], c[1:]
        if name == "groupadd":
            self._append("/etc/group", f"{args[-1]}:x:990:\n")
        elif name == "useradd":
            home = args[args.index("--home-dir") + 1]
            shell = args[args.index("--shell") + 1]
            self._append("/etc/passwd", f"{args[-1]}:x:99{len(self.ran)}:990::{home}:{shell}\n")
        elif name == "usermod" and "--append" in args:
            lines = self.files["/etc/group"].splitlines()
            g = args[args.index("--groups") + 1]
            self.files["/etc/group"] = "".join(
                (ln + ("," if not ln.endswith(":") else "") + args[-1] if ln.startswith(g + ":") else ln) + "\n"
                for ln in lines)
        elif name == "install" and "-d" in args:
            self.stats[args[-1]] = (args[args.index("-o") + 1], args[args.index("-g") + 1],
                                    int(args[args.index("-m") + 1], 8))
        elif name == "install":
            self.files[args[-1]] = Path(args[-2]).read_text()
            self.stats[args[-1]] = (args[args.index("-o") + 1] if "-o" in args else self.actor,
                                    args[args.index("-g") + 1] if "-g" in args else self.actor,
                                    int(args[args.index("-m") + 1], 8))
        elif name == S.VISUDO:
            assert Path(args[-1]).is_file()
            return ok if self.visudo_ok else subprocess.CompletedProcess(cmd, 1, "", "syntax error")
        elif name == "tee":
            self._append(args[-1], input)
        elif name == "mkdir":
            self.stats[args[-1]] = (self.actor, self.actor, 0o700)
        elif name == "setfacl" and "-b" in args:
            self.acl.pop(args[-1], None)
        elif name == "chmod" and args[-2] == "go-w":
            o, g, m = self.stats[args[-1]]
            self.stats[args[-1]] = (o, g, m & ~0o022)
        elif name == "chown" and ":" in args[0]:
            u, g = args[0].split(":")
            _, _, m = self.stats[args[-1]]
            self.stats[args[-1]] = (u, g or u, m)
        elif name in ("chmod", "chown", "cp", "rm", "mv", "find"):
            if name == "mv":
                self.stats[args[-1]] = self.stats.get(args[-2], ("root", "root", 0o755))
                for f in [f for f in self.files if f.startswith(args[-2] + "/")]:
                    self.files[args[-1] + f[len(args[-2]):]] = self.files.pop(f)
        elif name == "setfacl":
            spec = args[args.index("-m") + 1]
            g, perm = spec.split(":")[1], spec.split(":")[2].replace("X", "x").replace("-", "") or ""
            perm = {"x": "--x", "rwx": "rwx"}[perm]
            pre = "default:" if "-d" in args else ""
            self.acl.setdefault(args[-1], set()).add(f"{pre}group:{g}:{perm}")
        else:
            raise AssertionError(f"unexpected command {cmd}")
        return ok

    def _append(self, path, text):
        self.files[path] = self.files.get(path, "") + text


def plan(host, **kw):
    return S.plan(OWNER, [CDIR], host, home=HOME, **kw)


def run_all(host, **kw):
    steps = plan(host, **kw)
    assert S.apply(steps, host, out=lambda s: None) == 0
    return steps


class StrictSetupTest(unittest.TestCase):
    def test_fresh_machine_gets_every_piece(self):
        h = FakeHost()
        run_all(h)
        users = S._db(h, "/etc/passwd")
        self.assertEqual(users["ak-agent"][5:], ["/var/lib/agentrykit-agent", "/usr/sbin/nologin"])
        self.assertEqual(users["ak-gate"][5:], ["/var/lib/agentrykit-gate", "/usr/sbin/nologin"])
        self.assertEqual(S._db(h, "/etc/group")["ak-agents"][3], OWNER)       # the owner is in the group
        self.assertEqual(h.stat("/var/lib/agentrykit/robin"), (OWNER, "ak-agents", 0o750))
        self.assertEqual(h.stat("/var/lib/agentrykit/robin/xfer"), (OWNER, "ak-agents", 0o750))
        sud = h.read("/etc/sudoers.d/agentrykit-robin")
        self.assertIn("Defaults:robin use_pty", sud)
        self.assertIn("robin ALL=(ak-agent,ak-gate) NOPASSWD: /opt/agentrykit/libexec/ak-agent-entry, "
                      "/opt/agentrykit/libexec/ak-gate-entry", sud)
        self.assertEqual(h.stat("/etc/sudoers.d/agentrykit-robin"), ("root", "root", 0o440))
        for kind in ("agent", "gate"):
            self.assertEqual(h.stat(f"/opt/agentrykit/libexec/ak-{kind}-entry"), ("root", "root", 0o755))
            self.assertIn(f'[ "$(id -un)" = "ak-{kind}" ]', h.read(f"/opt/agentrykit/libexec/ak-{kind}-entry"))
        for deny in ("/etc/cron.deny", "/etc/at.deny"):
            self.assertEqual(h.read(deny).split(), ["ak-agent", "ak-gate"])
        self.assertTrue(S.installed(h))

    def test_second_run_changes_nothing(self):
        h = FakeHost()
        run_all(h)
        before = dict(h.files), dict(h.stats), len(h.ran)
        self.assertEqual(plan(h), [])
        self.assertEqual((dict(h.files), dict(h.stats), len(h.ran)), before)

    def test_partial_machine_only_does_what_is_missing(self):
        h = FakeHost()
        h.files["/etc/group"] += "ak-agents:x:990:robin\n"
        h.files["/etc/cron.deny"] = "ak-agent\n"
        steps = plan(h)
        cmds = [c for s in steps for c in s.cmds]
        self.assertNotIn(["sudo", "groupadd", "--system", "ak-agents"], cmds)
        self.assertFalse(any("usermod" in c for c in cmds))
        cron = [s for s in steps if "cron.deny" in s.what]
        self.assertEqual(cron[0].content, "ak-gate\n")                       # only the missing name

    def test_sudoers_validated_before_install_and_bad_file_never_installed(self):
        h = FakeHost()
        h.visudo_ok = False
        steps = plan(h)
        sud = next(s for s in steps if "sudoers" in s.what)
        self.assertEqual(sud.cmds[0][:2], [S.VISUDO, "-cf"])
        self.assertEqual(sud.cmds[1][:2], ["sudo", "install"])
        self.assertEqual(S.apply(steps, h, out=lambda s: None), 1)
        self.assertIsNone(h.read("/etc/sudoers.d/agentrykit-robin"))
        self.assertIsNone(h.read("/etc/cron.deny"))                         # it stopped there

    @unittest.skipUnless(Path("/usr/sbin/visudo").exists(), "no visudo")
    def test_sudoers_text_passes_real_visudo(self):
        with tempfile.NamedTemporaryFile("w", suffix=".sudoers") as f:
            f.write(S.sudoers_text("robin.smith"))
            f.flush()
            r = subprocess.run(["/usr/sbin/visudo", "-cf", f.name], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_dotted_owner_gets_a_drop_in_sudo_reads(self):
        # sudo's #includedir skips names with '.', so the file name must not carry the dot
        self.assertEqual(S.sudoers_name("robin.smith"), "/etc/sudoers.d/agentrykit-robin_smith")

    def test_unsafe_owner_names_refused(self):
        for bad in ("root", "ak-agent", "a b", "x,ALL", "Bob", "x:y", ""):
            with self.assertRaises(S.SetupError, msg=bad):
                S.plan(bad, [CDIR], FakeHost(), home=HOME)

    def test_drvfs_refused(self):
        h = FakeHost(MOUNTS + "C:\\ /mnt/c 9p rw 0 0\n")
        with self.assertRaises(S.SetupError) as e:
            S.plan(OWNER, ["/mnt/c/Users/r/.claude"], h, home=HOME)
        self.assertIn("9p", str(e.exception))
        self.assertEqual(S.no_modes(h, "/home/robin/repo"), "")

    def test_claude_dir_shared_with_group_by_acl(self):
        h = FakeHost()
        steps = run_all(h)
        acl = h.acl[CDIR]
        self.assertIn("group:ak-agents:rwx", acl)
        self.assertIn("default:group:ak-agents:rwx", acl)                     # new files (token refresh) too
        self.assertEqual(h.acl[HOME], {"group:ak-agents:--x"})               # pass through home, no listing
        acl_cmds = [c for s in steps for c in s.cmds if c[0] == "setfacl"]
        self.assertTrue(all(c[0] != "sudo" for c in acl_cmds))               # the owner's own files: no sudo
        flat = [w for s in steps for c in s.cmds for w in c]
        self.assertNotIn("claude", flat)                                      # it is not signed in to Claude

    def test_every_protected_entry_made_by_the_owner_before_agents_can(self):
        # a missing CLAUDE.md or .mcp.json in the shared config dir could be created by ak-agent and
        # then loaded by every chat; setup makes each one, owner-owned and not group-writable
        h = FakeHost()
        run_all(h)
        for n in S.RUNS_CODE:
            p = f"{CDIR}/{n}"
            self.assertIsNotNone(h.stat(p), n)
            self.assertEqual(h.stat(p)[0], OWNER, n)
            self.assertFalse(h.stat(p)[2] & 0o022, n)
            self.assertNotIn(p, h.acl, n)
            if n not in S.RUNS_CODE_DIRS:
                self.assertEqual(h.files[p], "{}\n" if n.endswith(".json") else "", n)
        self.assertFalse([c for c in h.ran if c[0] == "sudo" and CDIR in c[-1]])   # the owner's, no sudo
        self.assertEqual(plan(h), [])                                              # and only once

    def test_setup_run_as_root_leaves_the_shared_entries_the_owners(self):
        # `sudo ak strict setup --owner sam` ran mkdir/install as root, so CLAUDE.md, commands/ etc.
        # were uid 0 and akd refused every launch ("owned by uid 0, not the owner")
        h = FakeHost()
        h.actor = "root"
        del h.stats[CDIR]                                                    # the config dir made by setup too
        run_all(h, as_root=True)
        for p in [CDIR] + [f"{CDIR}/{n}" for n in S.RUNS_CODE]:
            self.assertEqual(h.stat(p)[:2], (OWNER, OWNER), p)
        self.assertFalse([c for c in h.ran if c[0] == "sudo"])                # root already: no sudo
        self.assertEqual(plan(h, as_root=True), [])

    def test_existing_protected_file_is_never_replaced(self):
        h = FakeHost()
        h.files[f"{CDIR}/CLAUDE.md"] = "mine\n"
        h.stats[f"{CDIR}/CLAUDE.md"] = (OWNER, OWNER, 0o644)
        run_all(h)
        self.assertEqual(h.files[f"{CDIR}/CLAUDE.md"], "mine\n")
        self.assertFalse([c for c in h.ran if c[0] == "install" and c[-1] == f"{CDIR}/CLAUDE.md"])

    def test_dry_run_prints_every_command_and_runs_none(self):
        h = FakeHost()
        steps = plan(h)
        args = mock.Mock(owner=None, claude_dir=[CDIR], dry_run=True, yes=False)
        buf = io.StringIO()
        with mock.patch.object(S, "plan", return_value=steps), contextlib.redirect_stdout(buf), \
                mock.patch.object(S.sys, "platform", "linux"):
            rc = S.cmd_setup(args)
        self.assertEqual(rc, 0)
        self.assertEqual(h.ran, [])
        out = buf.getvalue()
        for s in steps:
            for c in s.cmds:
                self.assertIn(" ".join(w if w != "{src}" else "<file below>" for w in c), out)
        self.assertIn("Defaults:", out)                                        # file contents shown too
        self.assertIn("dry run: nothing changed", out)

    def test_cli_registers_strict_setup(self):
        from agentrykit.cli import build_parser
        a = build_parser().parse_args(["strict", "setup", "--dry-run", "--claude-dir", "/x"])
        self.assertTrue(a.dry_run)
        self.assertEqual(a.claude_dir, ["/x"])

    def test_real_host_refuses_to_run_under_tests(self):
        with self.assertRaises(RuntimeError):
            S.Host().run(["true"])

    def test_unsupported_platform_refused(self):
        args = mock.Mock(owner=None, claude_dir=[], dry_run=True, yes=False)
        with mock.patch.object(S.sys, "platform", "win32"), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(S.cmd_setup(args), 2)


class KernelNotesTest(unittest.TestCase):
    def notes(self, **files):
        h = FakeHost()
        h.files.update(files)
        return {n: (st, d) for st, n, d, _ in S.kernel_notes(h)}

    def test_switches(self):
        n = self.notes(**{S.SYSCTL_HARDLINKS: "0\n", S.SYSCTL_TIOCSTI: "1\n"})
        self.assertEqual(n["protected links"][0], "fail")
        self.assertEqual(n["tty injection"][0], "warn")
        n = self.notes(**{S.SYSCTL_HARDLINKS: "1\n", S.SYSCTL_TIOCSTI: "0\n"})
        self.assertEqual({v[0] for v in n.values()}, {"ok"})
        self.assertEqual(self.notes(**{S.SYSCTL_HARDLINKS: "1\n"})["tty injection"][0], "ok")   # old kernel

    def test_doctor_shows_strict_rows_only_after_setup(self):
        from agentrykit import doctor as D
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        d = D.Doctor(root, None)
        with mock.patch.object(D.sys, "platform", "linux"):
            d.check_strict(FakeHost())
        self.assertEqual(d.checks, [])                                         # guard-only machine: silent
        h = FakeHost(MOUNTS + f"x {root} 9p rw 0 0\n")
        h.files["/etc/passwd"] += "ak-agent:x:991:990::/var/lib/agentrykit-agent:/usr/sbin/nologin\n"
        h.files[S.SYSCTL_HARDLINKS] = "1\n"
        with mock.patch.object(D.sys, "platform", "linux"), \
                mock.patch.object(S, "default_claude_dirs", return_value=[]):
            d.check_strict(h)
        rows = {c.name: c.status for c in d.checks}
        self.assertEqual(rows["strict setup"], "warn")                        # half done
        self.assertEqual(rows["strict fs"], "fail")                           # repo on 9p
        self.assertEqual(rows["protected links"], "ok")


if __name__ == "__main__":
    unittest.main()
