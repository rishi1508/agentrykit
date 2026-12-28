"""Heavy work a chat started outside the queue goes behind everything else by itself, found by its CPU use."""
import os
import shutil
import subprocess
import sys
import time
import unittest
from unittest import mock

from agentrykit import load, offqueue as O, procfs, slots


def proc(ppid, argv, cpu=0.0, start=10**15, env=""):
    return {"ppid": ppid, "argv": argv, "cpu": cpu, "start": start, "env": env}


@unittest.skipUnless(sys.platform == "linux", "reads /proc and cgroups")
class Panes(unittest.TestCase):
    """A machine of one pane: a chat (10) under its shell (9), and what the test puts beside it."""
    def setUp(self):
        self.ps = {9: proc(1, ["sh", "start"], start=1), 10: proc(9, ["claude", "--x"], cpu=500, start=2)}
        self.moved, self.niced, self.who = [], [], ["Shop", "Lead"]
        self.pane = [0, 10**9]                  # what it had used, and how much more at each look
        O._last.clear()
        O._panes.clear()
        O._at = 0.0
        env = {k: v for k, v in os.environ.items() if k != "AGENTRYKIT_NO_SCOPE"}
        for p in (mock.patch.object(procfs, "HAS_PROC", True),
                  mock.patch.object(load, "_cgroups", lambda: ["a/tmux-spawn-1.scope", "a/ardia.scope"]),
                  mock.patch.object(load, "_text", lambda _f: " ".join(map(str, self.ps))),
                  mock.patch.object(load, "_cg_cpu", self.cpu), mock.patch.object(load, "_projects", lambda: []), mock.patch.object(load, "_whose", lambda _k, _p: self.who),
                  mock.patch.object(procfs, "text", self.stat), mock.patch.object(procfs, "read", self.read),
                  mock.patch.object(O, "_move", lambda t: self.moved.append(sorted(t)) or True),
                  mock.patch.object(O, "_nice", lambda t: self.niced.append(sorted(t)) or True),
                  mock.patch.dict(os.environ, env, clear=True)):
            p.start()
            self.addCleanup(p.stop)
        O.tick(100.0)                           # the first look only remembers

    def cpu(self, _dir):
        self.pane[0] += self.pane[1]
        return self.pane[0]

    def stat(self, pid, _name):
        p = self.ps[int(pid)]
        f = ["S", str(p["ppid"])] + ["0"] * 9 + [str(int(p["cpu"] * os.sysconf("SC_CLK_TCK"))), "0", "0", "0"] + ["0"] * 4
        return f"{pid} (x) " + " ".join([*f, str(p["start"]), "0"])

    def read(self, pid, name):
        p = self.ps[int(pid)]
        return ("\0".join(p["argv"]) if name == "cmdline" else p["env"]).encode() + b"\0"

    def test_any_program_that_is_busy_moves_with_all_it_started(self):
        self.ps |= {20: proc(10, ["/bin/bash", "-c", "node mkt.mjs"]), 21: proc(20, ["node", "/x/mkt.mjs", "a"], cpu=20),
                    30: proc(10, ["node", "server.js"], cpu=2)}
        self.assertEqual(O.tick(130.0), ["Shop: mkt.mjs of Lead runs outside the queue; it now goes behind everything else"])
        self.assertEqual((self.moved, self.niced), ([[20, 21]], [[20, 21]]))

    def test_many_short_runs_of_one_command_count_together(self):
        self.ps[20] = proc(10, ["/bin/bash", "loop.sh"], cpu=1)
        self.assertEqual(O.tick(130.0), [])
        self.ps[20]["cpu"] = 25                 # its own total holds its children that ended
        self.assertEqual(len(O.tick(160.0)), 1)

    def test_what_was_counted_before_is_not_counted_again_when_it_ends(self):
        self.ps |= {20: proc(10, ["/bin/bash", "x.sh"]), 21: proc(20, ["node", "a.js"], cpu=14)}
        self.assertEqual(O.tick(130.0), [])
        del self.ps[21]
        self.ps[20]["cpu"] = 14
        self.assertEqual(O.tick(160.0), [])

    def test_a_daemon_that_let_go_counts_too(self):
        self.ps[40] = proc(1, ["/jdk/bin/java", "org.gradle.launcher.daemon.bootstrap.GradleDaemon"], cpu=40)
        O.tick(130.0)
        self.assertEqual(self.moved, [[40]])

    def test_a_quiet_pane_is_not_looked_into_and_an_old_program_gets_one_look_first(self):
        self.pane[1] = 1_000_000
        self.ps[20] = proc(10, ["node", "server.js"], cpu=900, start=3)
        self.assertEqual(O.tick(130.0), [])
        self.assertNotIn("20", O._last)
        self.pane[1] = 10**9
        self.assertEqual(O.tick(160.0), [], "what it used in its life says nothing about now")
        self.ps[20]["cpu"] += 25
        self.assertEqual(len(O.tick(190.0)), 1)

    def test_the_chat_itself_stays(self):
        self.ps[10]["cpu"] += 100
        self.ps[9]["cpu"] += 100
        self.assertEqual(O.tick(130.0), [])

    def test_left_alone(self):
        for argv, env in ((["node", "vitest"], "AK_SLOT_KIND=browser"), (["node", "x"], "A=1\0AK_GATE=1"), (["node", "x"], "AK_HEAVY_OK=why"),
                          (["/usr/bin/python3", "-m", "agentrykit", "merge"], ""), (["/sdk/qemu-system-x86_64", "-avd"], ""),
                          (["/bin/sh", "./gradlew", "bundleRelease"], "")):
            self.ps |= {20: proc(10, ["/bin/bash", "-c", "x"]), 21: proc(20, argv, cpu=60, env=env), 22: proc(21, ["cc1"], cpu=60)}
            O._last.clear()
            self.assertEqual(O.tick(130.0), [], argv)
            O._at = 100.0

    def test_not_a_chat_of_the_kit(self):
        self.ps[20] = proc(10, ["node", "x"], cpu=60)
        self.who = None
        self.assertEqual(O.tick(130.0), [])
        del self.ps[10]                         # no chat in the pane: the owner's own shell
        self.assertEqual(O._started([str(p) for p in self.ps]), {})

    def test_switched_off(self):
        self.ps[20] = proc(10, ["node", "x"], cpu=60)
        with mock.patch.dict(os.environ, {"AGENTRYKIT_NO_SCOPE": "1"}):
            self.assertEqual(O.tick(130.0), [])


class RealTest(unittest.TestCase):
    def test_the_slots_job_goes_before_all_work_outside(self):
        self.assertGreaterEqual(slots.OWN_WEIGHT, 5 * O.WEIGHT)
        self.assertLess(slots.OWN_WEIGHT, 100, "chats first")

    @unittest.skipUnless(procfs.HAS_PROC, "reads /proc")
    def test_it_moves_and_gets_nice_19_for_real(self):
        if not slots.own_share("true") or not shutil.which("busctl"):
            self.skipTest("no systemd user session here")
        p = subprocess.Popen(["sleep", "30"], start_new_session=True)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        self.assertEqual(O._nice([p.pid]), os.nice(0) < O.NICE)      # a night run is at nice 19 already
        self.assertEqual(os.getpriority(os.PRIO_PROCESS, p.pid), O.NICE)
        self.assertFalse(O._nice([p.pid]), "once is enough")
        self.assertTrue(O._move([p.pid, 999999999]))
        end = time.monotonic() + 5
        while O.OUTSIDE not in procfs.text(str(p.pid), "cgroup") and time.monotonic() < end:
            time.sleep(0.05)
        self.assertIn(f"{O.OUTSIDE}/{slots.TESTS_SCOPE}", procfs.text(str(p.pid), "cgroup"))
        with open(f"{load.CG}/{load.app_slice()}/{O.OUTSIDE}/cpu.weight") as f:
            self.assertEqual(int(f.read()), O.WEIGHT)


if __name__ == "__main__":
    unittest.main()
