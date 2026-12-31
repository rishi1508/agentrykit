"""What the computer is busy with: tests and builds, chats, AgentryKit itself, other programs, free."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import homepanel as P
from agentrykit import load as L
from agentrykit import term

GB = 1 << 30
PROJECTS = [("Shop", "shop-1", "/code/shop"), ("Bot", "bot-2", "/code/bot")]
APPS = f"user.slice/user-{os.getuid()}.slice/user@{os.getuid()}.service/app.slice"


def reading(kit=1.2, other=4.1, free=18.8, cpu=(24.0, 12.1, 2.1, 14.1, 47.7)):
    three = lambda v, n=1: dict(zip(L.PARTS, (x * n for x in v)))  # noqa: E731
    return {"at": 0, "every": 10, "note": "", "swap": 0, "mem": {**three((3, 4, kit, other, free), GB), "total": (7 + kit + other + free) * GB},
            "cpu": three(cpu) if cpu else None, "others": [{"name": "browser", "mem": GB, "cpu": 3.0}],
            "users": [{"project": "Shop", "chat": "Shop Lead", "mem": 6 * GB, "cpu": 30.0},
                      {"project": "Bot", "chat": "Bot's Assistant", "mem": 2.2 * GB, "cpu": 8.4}]}


class Machine:
    """A made-up /sys/fs/cgroup with its processes."""

    def __init__(self, tmp):
        self.root, self.env, self.cmd, self.start = Path(tmp), {}, {}, {}
        (self.root / "cgroup.controllers").write_text("")
        self.mem = {"MemTotal": 32 * GB, "MemAvailable": 20 * GB}
        self.ticks = (100, 1000)

    def group(self, path, pids, usec=0, **mem):
        d = self.root / path
        d.mkdir(parents=True, exist_ok=True)
        (d / "cgroup.procs").write_text("".join(f"{p}\n" for p in pids))
        (d / "memory.stat").write_text("".join(f"{k} {v}\n" for k, v in mem.items()))
        (d / "cpu.stat").write_text(f"usage_usec {usec}\nuser_usec 0\n")

    def read(self, pid, name):
        pid = int(pid)
        if name == "environ":
            return "\0".join(f"{k}={v}" for k, v in self.env.get(pid, {}).items()).encode()
        if name == "cmdline":
            return self.cmd.get(pid, b"sh\0")
        if name == "stat":
            return f"{pid} (x) S 1 {'0 ' * 17}{self.start.get(pid, pid)} 0".encode()
        return b"prog\n"

    def sample(self, prev=None, now=1000.0):
        with mock.patch.multiple(L, CG=str(self.root), _projects=lambda: PROJECTS, _meminfo=lambda: self.mem, _cpu_ticks=lambda: self.ticks), \
                mock.patch.object(L.procfs, "read", self.read), mock.patch.object(L.procfs, "HAS_PROC", True):
            return L.sample(prev, now)


class CgroupTest(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.m = Machine(t.name)
        self.m.env[10] = {"AGENTRYKIT_STATE_DIR": "/s/shop-1", "AGENTRYKIT_NAME": "Shop Lead", "HOME": "/x"}

    def test_the_parts_make_up_the_whole_and_file_cache_is_free(self):
        self.m.group(f"{APPS}/tmux-spawn-a.scope", [10], anon=3 * GB, shmem=GB, file=9 * GB, kernel=2 * GB, slab_reclaimable=GB)
        d = self.m.sample()
        self.assertEqual(d["mem"], {"tests": 0, "chats": 5 * GB, "kit": 0, "other": 7 * GB, "free": 20 * GB, "total": 32 * GB})
        self.assertIsNone(d["cpu"], "one reading says nothing about the CPU")
        self.assertEqual([(u["project"], u["chat"]) for u in d["users"]], [("Shop", "Shop Lead")])

    def test_a_job_whose_starter_has_ended_stays_the_kits(self):
        scope = f"{APPS}/tmux-spawn-a.scope"
        self.m.group(scope, [10, 11], anon=GB)
        first = self.m.sample()
        self.m.group(scope, [11], anon=2 * GB, usec=5_000_000)         # the chat is gone, its test run is not
        self.m.ticks = (200 + 600, 1000 + 1000)
        d = self.m.sample(first, 1010.0)
        self.assertEqual(d["mem"]["chats"], 2 * GB)
        self.assertEqual(d["users"][0]["chat"], "Shop Lead")
        hz = os.sysconf("SC_CLK_TCK")
        self.assertAlmostEqual(d["cpu"]["chats"], 100 * 5 / (1000 / hz))
        self.assertAlmostEqual(sum(d["cpu"].values()), 100)

    def test_a_browser_with_an_agents_program_inside_stays_the_owners(self):
        self.m.group(f"{APPS}/tmux-spawn-a.scope", [10], anon=GB)
        self.m.group(f"{APPS}/app-browser-1.scope", [5, 10], anon=4 * GB)
        self.assertEqual(self.m.sample()["mem"]["chats"], GB)
        self.m.start[5] = 99                                          # started by the agent: the agent's is the oldest
        self.assertEqual(self.m.sample()["mem"]["chats"], 5 * GB)

    def test_services_and_containers_of_a_project_count(self):
        self.m.group(f"{APPS}/tmux-spawn-a.scope", [10], anon=GB)
        self.m.group(f"{APPS}/agentrykit-boot.service", [1], anon=GB)
        self.m.group("system.slice/docker-abc.scope", [7], anon=GB)
        self.m.group("system.slice/docker-def.scope", [8], anon=GB)
        out = {"abc": "/db|/code/bot/dev||\n", "def": "/mine|/home/me/else||\n"}
        run = lambda argv, **k: mock.Mock(stdout=out[argv[-1]])  # noqa: E731
        with mock.patch.object(L.subprocess, "run", run):
            d = self.m.sample()
        self.assertEqual({(u["project"], u["chat"]) for u in d["users"]},
                         {("Shop", "Shop Lead"), (L.KIT, "agentrykit-boot"), ("Bot", "container db")})

    def test_a_projects_own_services_count_as_its_tests(self):
        self.m.group(f"{APPS}/tmux-spawn-a.scope", [10], anon=GB)
        root = PROJECTS[1][2]
        self.m.group(f"{APPS}/shop-night-1.service", [2_000_000_020, 10], anon=2 * GB)      # by its name
        self.m.cmd[2_000_000_021] = f"bash\0{root}/night.sh\0".encode()                      # by its script
        self.m.group(f"{APPS}/run-u5.service", [2_000_000_021], anon=3 * GB)
        self.m.cmd[2_000_000_022] = f"node\0{root}-wt/T-1/x.js\0".encode()                   # in a worktree
        self.m.group(f"{APPS}/run-u6.service", [2_000_000_022], anon=GB)
        self.m.cmd[2_000_000_023] = f"player\0{root}er/film\0".encode()                      # a folder that only starts the same
        self.m.group(f"{APPS}/player.service", [2_000_000_023], anon=GB)
        self.m.group(f"{APPS}/shopping.service", [2_000_000_024], anon=GB)
        d = self.m.sample()
        self.assertEqual({(u["project"], u["chat"]): u["mem"] // GB for u in d["users"]},
                         {("Shop", "Shop Lead"): 1, ("Shop", L.TESTS): 2, (PROJECTS[1][0], L.TESTS): 4})
        self.assertEqual(d["mem"]["tests"], 6 * GB)

    def test_more_than_is_in_use_is_never_shown(self):
        self.m.group(f"{APPS}/tmux-spawn-a.scope", [10], anon=30 * GB)
        self.assertEqual(self.m.sample()["mem"], {"tests": 0, "chats": 12 * GB, "kit": 0, "other": 0, "free": 20 * GB, "total": 32 * GB})

    def test_tests_chats_and_the_kits_own_panes_are_told_apart(self):
        self.m.env[11] = {**self.m.env[10], "AGENTRYKIT_TICKET": "T-1"}
        self.m.env[12] = {"AGENTRYKIT_STATE_DIR": "/s/bot-2"}
        self.m.group(f"{APPS}/tmux-spawn-a.scope", [10], anon=GB)
        self.m.group(f"{APPS}/agentrykit-tests-5-1.scope", [11], anon=3 * GB)      # what `ak slot run` started
        self.m.group(f"{APPS}/tmux-spawn-b.scope", [12], anon=GB // 2)            # a board
        self.m.group(f"{APPS}/agentrykit-tick.service", [13], anon=GB // 2)
        d = self.m.sample()
        self.assertEqual(d["mem"], {"tests": 3 * GB, "chats": GB, "kit": GB, "other": 7 * GB, "free": 20 * GB, "total": 32 * GB})
        self.assertIn(("Shop", L.TESTS), [(u["project"], u["chat"]) for u in d["users"]])

    def test_without_a_cgroup_per_pane_it_reads_processes(self):
        me = os.getpid()
        tree = {me: (1, ["Shop", "Shop Lead"]), 2_000_000_000: (me, None), 1: (0, None)}
        with mock.patch.object(L, "_procs_linux", lambda p: (tree, {k: 7 for k in tree})):
            d = self.m.sample()
        self.assertEqual(d["every"], L.EVERY_SLOW)
        self.assertIn("once a minute", d["note"])
        self.assertEqual(d["raw"]["use"]["Shop\tShop Lead"][1], 14, "a program the chat started is the chat's")


class MacTest(unittest.TestCase):
    OUT = {"sysctl": "17179869184\n",
           "vm_stat": 'Mach Virtual Memory Statistics: (page size of 16384 bytes)\nPages free:  1000.\n"Translation faults":  9.\n'
                      "Anonymous pages:  300000.\nPages purgeable:  10000.\nPages wired down:  100000.\n"
                      "Pages occupied by compressor:  50000.\nFile-backed pages:  90000.\n",
           "ps": "  10     1  40.0 claude AGENTRYKIT_STATE_DIR=/s/shop-1 AGENTRYKIT_NAME=Shop Lead HOME=/srv/me\n"
                 "  11    10  80.0 node test.js\n  12     1   8.0 /Applications/Mail.app HOME=/srv/me\n",
           "top": "Processes: 3 total\nPhysMem: 15G used\n\nPID    MEM\n12     500M\n11     1024M+\n10     512M-\n"}

    def test_the_mac_reading(self):
        with mock.patch.object(L, "_out", lambda *a, **k: self.OUT[a[0]]), mock.patch.object(L, "_projects", lambda: PROJECTS), \
                mock.patch.object(L.procfs, "HAS_PROC", False), mock.patch.object(L.os, "cpu_count", lambda: 8):
            d = L.sample({}, 5.0)
        self.assertEqual(d["mem"]["chats"], int(1.5 * GB))
        self.assertEqual(d["mem"]["total"] - d["mem"]["free"], 440000 * 16384)
        self.assertEqual({k: round(v, 1) for k, v in d["cpu"].items()}, {"tests": 0.0, "chats": 15.0, "kit": 0.0, "other": 1.0, "free": 84.0})
        self.assertEqual([(u["project"], u["chat"]) for u in d["users"]], [("Shop", "Shop Lead")])
        self.assertIn("containers count as other", d["note"])


class ReaderTest(unittest.TestCase):
    def test_one_reading_serves_every_pane(self):
        with tempfile.TemporaryDirectory() as t, mock.patch.object(L, "_file", lambda: Path(t) / "load.json"):
            calls = []

            def sample(prev, now):
                calls.append(now)
                return {**reading(), "at": now}
            with mock.patch.object(L, "sample", sample):
                for now in (1000, 1001, 1005, 1009):
                    self.assertEqual(L.read(now)["at"], 1000)
                self.assertEqual(L.read(1011)["at"], 1011)
                self.assertEqual(calls, [1000, 1011])
                import fcntl
                with open(Path(t) / "load.lock", "w") as other:
                    fcntl.flock(other, fcntl.LOCK_EX)
                    self.assertEqual(L.read(1030)["at"], 1011, "another pane is reading: the last one is shown")
                    self.assertIsNone(L.read(1011 + L.OLD), "an old one is not shown as now")
            with mock.patch.object(L, "sample", side_effect=OSError):
                self.assertIsNone(L.read(9000))
            json.loads((Path(t) / "load.json").read_text())


class HungriestTest(unittest.TestCase):
    """Whose chat uses the most, and which of its programs."""
    def test_the_largest_chat_of_a_project_and_its_largest_program(self):
        d = {"users": [{"project": L.KIT, "chat": "x", "mem": 20 * GB}, {"project": "Shop", "chat": "Dev · T-7", "mem": 13 * GB},
                       {"project": "Bot", "chat": "b", "mem": GB}]}
        me, bot = ["Shop", "Dev · T-7"], ["Bot", "b"]
        tree = {1: (0, me), 2: (1, None), 3: (1, None), 4: (1, None), 5: (0, bot)}
        cmd = {1: b"claude\0--append\0run vitest\0", 2: b"node (vitest 1)\0", 3: b"/usr/bin/node\0/x/node_modules/vitest/dist/w.js\0",
               4: b"/usr/bin/python3\0-I\0/x/tool.py\0", 5: b"java\0org.gradle.GradleDaemon\0"}
        mem = {1: 3 * GB, 2: 2 * GB, 3: 2 * GB, 4: GB, 5: 9 * GB}
        with mock.patch.multiple(L, read=lambda now=None: d, _projects=lambda: [("Shop", "shop-1", "/p/shop"), ("Bot", "bot-1", "/p/bot")],
                                 _procs_linux=lambda projects: (tree, {}), _pss=mem.get), \
                mock.patch.object(L.procfs, "read", lambda pid, name: cmd[pid]), mock.patch.object(L.procfs, "HAS_PROC", True):
            self.assertEqual(L.hungriest(), {"project": "Shop", "root": "/p/shop", "chat": "Dev · T-7", "mem": 13 * GB,
                                             "program": "vitest", "program_mem": 4 * GB})
            cmd[2] = cmd[3] = b""
            self.assertEqual(L.hungriest()["program"], "claude")
            d["users"] = d["users"][:1]
            self.assertIsNone(L.hungriest())

    def test_no_reading_is_none(self):
        with mock.patch.multiple(L, read=lambda now=None: None, _projects=lambda: []):
            self.assertIsNone(L.hungriest())


class WordsTest(unittest.TestCase):
    def test_whole_numbers_add_up(self):
        for v in ((33.3, 33.3, 33.4), (0.4, 0.4, 99.2), (38.5, 14.5, 47)):
            self.assertEqual(sum(L.whole(dict(zip(("tests", "other", "free"), v))).values()), 100)

    def test_the_command_names_projects_and_chats(self):
        s = "\n".join(L.summary(reading()) + L.by_chat(reading()))
        for x in ("Tests and builds", "Chats", "AgentryKit itself", "Other programs", "Free", "Shop Lead", "Bot's Assistant", "browser", "1.2 GB"):
            self.assertIn(x, s)
        self.assertEqual(L.summary(None), ["  not read yet"])

    def test_projects_are_sorted_by_their_larger_share_and_unread_is_a_dash(self):
        d = reading()
        d["users"] = [{"project": "Shop", "chat": "a", "mem": 2 * GB, "cpu": 19.0}, {"project": "Bot", "chat": "b", "mem": GB, "cpu": 22.0},
                      {"project": "Docs", "chat": "c", "mem": 9 * GB, "cpu": 1.0}]
        d["others"][0]["cpu"] = None
        out = L.summary(d)
        self.assertEqual([ln.split()[0] for ln in out if ln.split()[:1] and ln.split()[0] in ("Shop", "Bot", "Docs")], ["Docs", "Bot", "Shop"])
        self.assertRegex(next(ln for ln in out if "browser" in ln), r" -  +1\.0 GB$")


class PaneTest(unittest.TestCase):
    def pane(self, d, w, lv=0):
        return P.ansi(P._computer({"load": d}, w, lv), "", False)

    def test_the_parts_fit_every_width(self):
        for w in range(18, 80):
            for cpu in ((100, 0, 0, 0, 0), (24.4, 12, 2, 14.3, 47.3), None):
                for lv in range(-1, 6):
                    t = self.pane(reading(kit=100.5, cpu=cpu), w, lv)
                    self.assertLessEqual(max(map(term.width, t)), w, (w, lv, t))

    def test_figures_and_bars(self):
        t = self.pane(reading(), 37)
        self.assertEqual(t[0], "THIS COMPUTER")
        self.assertEqual(sum(t[1].count(c) for c in "▚█▒▓░"), 28)
        self.assertTrue(t[3].startswith("▚ Tests and builds") and " 24% " in t[3])
        self.assertTrue(t[5].startswith("▒ AgentryKit itself") and t[5].endswith("1.2 GB"))
        self.assertTrue(t[7].startswith("░ free") and t[7].endswith("18.8 GB"))

    def test_the_tests_carry_their_projects_names(self):
        d = reading()
        d["users"] += [{"project": p, "chat": L.TESTS, "mem": GB, "cpu": c} for p, c in (("Shop", 9.0), ("Bot", 30.0), ("Idle", 0.0))]
        self.assertTrue(self.pane(d, 37)[3].startswith("▚ Tests of Bot +1") or "Tests of Bot, Shop" in self.pane(d, 37)[3])
        self.assertIn("Tests of Bot, Shop", self.pane(d, 60)[3])
        self.assertIn("Tests of Bot, Shop", "\n".join(L.summary(d)))
        for w in range(18, 80):
            self.assertLessEqual(max(map(term.width, self.pane(d, w))), w, w)

    def test_not_known_is_said(self):
        self.assertIn("Not read yet", self.pane(None, 37))
        t = self.pane(reading(cpu=None), 37)
        self.assertIn("Not read yet", t[1])
        self.assertIn(" - ", t[3])

    def test_a_click_opens_the_details(self):
        self.assertEqual(P.at(P._computer({"load": reading()}, 37, 0), 3, 2), P.STATUS)


if __name__ == "__main__":
    unittest.main()
