"""Process facts without /proc (macOS): the same bytes, built from `ps`. The Linux path is the kernel's own."""
import os
import subprocess
import sys
import types
import unittest
from unittest import mock

from agentrykit import procfs as P

PS = {"-ww -o command=": "claude --resume abc\n",
      "-E -ww -o command=": "claude --resume abc AGENTRYKIT_TICKET=T-9 GREETING=hello big world HOME=/Users/sam\n",
      "-o ppid= -o state= -o time=": "  41 S+   1:02.50\n", "-o comm=": "/opt/homebrew/bin/claude\n", "-o etime=": " 1-02:03:04\n"}


def fake(cmd, **kw):
    if cmd[0] == "lsof":
        return types.SimpleNamespace(returncode=0, stdout="p77\nfcwd\nn/Users/sam/code\n")
    out = PS[" ".join(cmd[1:-2])] if cmd[-1] == "77" else ""
    return types.SimpleNamespace(returncode=0 if out else 1, stdout=out)


class WithoutProc(unittest.TestCase):
    def setUp(self):
        for p in (mock.patch.object(P, "HAS_PROC", False), mock.patch.object(subprocess, "run", fake)):
            p.start()
            self.addCleanup(p.stop)

    def test_the_bytes_read_like_proc(self):
        self.assertEqual(P.read(77, "cmdline"), b"claude\0--resume\0abc\0")
        self.assertEqual(P.read(77, "environ").split(b"\0"),
                         [b"AGENTRYKIT_TICKET=T-9", b"GREETING=hello big world", b"HOME=/Users/sam", b""])
        self.assertEqual(P.text(77, "stat").rsplit(")", 1)[1].split()[:2], ["S", "41"])
        self.assertEqual((P.cwd(77), P.age(77)), ("/Users/sam/code", 86400 + 2 * 3600 + 3 * 60 + 4))

    def test_a_missing_pid_or_a_hidden_environment_is_an_oserror(self):
        with self.assertRaises(OSError):
            P.read(78, "cmdline")
        with mock.patch.dict(PS, {"-E -ww -o command=": PS["-ww -o command="]}), self.assertRaises(OSError):
            P.read(77, "environ")

    def test_temp_folders_are_never_cleaned_when_their_users_cannot_be_seen(self):
        from agentrykit import watchdogs as W
        with mock.patch.object(W.os, "scandir", side_effect=AssertionError("looked for folders to remove")):
            self.assertEqual(W.tmp_clean({}, {}, 0.0, root="/tmp", tickets=""), [])


class Here(unittest.TestCase):
    def test_this_process(self):
        self.assertIn(b"python", P.read(os.getpid(), "cmdline").lower())
        self.assertTrue(P.alive(os.getpid()))
        self.assertGreaterEqual(P.age(os.getpid()), 0)

    def test_every_process_and_its_parent(self):
        for has in {P.HAS_PROC, False}:                  # /proc where there is one, and ps
            with mock.patch.object(P, "HAS_PROC", has):
                self.assertEqual(P.parents()[os.getpid()], os.getppid())

    def test_cpu_time_counts_without_proc(self):
        end = os.times().user + 0.3
        while os.times().user < end:
            pass
        with mock.patch.object(P, "HAS_PROC", False):
            self.assertRegex(P.text(os.getpid(), "stat").rsplit(")", 1)[1], r"^ [A-Z] \d+ (0 ){9}\d+ 0 ")

    @unittest.skipUnless(sys.platform.startswith("linux"), "compares ps with /proc")
    def test_ps_agrees_with_proc(self):
        me = os.getpid()
        real = P.text(me, "stat").rsplit(")", 1)[1].split()[1], P.read(me, "comm")
        with mock.patch.object(P, "HAS_PROC", False):
            self.assertEqual((P.text(me, "stat").rsplit(")", 1)[1].split()[1], P.read(me, "comm")), real)


if __name__ == "__main__":
    unittest.main()
