"""Watchdogs: memory/disk guard, renderer guard, site watch, crash recovery, idle watch, usage history,
their schedule in the watcher, the CLI and the cockpit entry."""
from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
from contextlib import redirect_stdout
from pathlib import Path

from agentrykit import channel as CH
from agentrykit import load as L
from agentrykit import watchdogs as WD

# the machine gate scheduler sees no load (slots.machine_load): a busy box's loadavg would cap two gates to 1
os.environ.setdefault("AGENTRYKIT_GATE_LOAD", "0")

GB = 1048576


def meminfo(d: Path, gb: float) -> str:
    f = d / "meminfo"
    f.write_text(f"MemTotal: 33554432 kB\nMemAvailable: {int(gb * GB)} kB\n")
    return str(f)


def psi(d: Path, some: float = 0.0, full: float = 0.0) -> str:
    f = d / "pressure"
    f.write_text(f"some avg10={some:.2f} avg60=0.00 avg300=0.00 total=1\nfull avg10={full:.2f} avg60=0.00 avg300=0.00 total=1\n")
    return str(f)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.root = self.d / "proj"
        self.root.mkdir()
        self._env = os.environ.get("AGENTRYKIT_STATE_DIR")
        os.environ["AGENTRYKIT_STATE_DIR"] = str(self.d / "state")
        self.cfg = {"channel": {"enabled": True}, "watchdogs": {"tmp_clean": False}}   # never this machine's /tmp
        self.top = None                                      # the chat that uses the most memory; never this machine's
        p = mock.patch.object(L, "hungriest", lambda now=None: self.top)
        p.start()
        self.addCleanup(p.stop)
        self.stall = None                                    # the chat whose run stalls most; never this machine's
        p = mock.patch.object(L, "stalled", lambda: self.stall)
        p.start()
        self.addCleanup(p.stop)

    def tearDown(self):
        if self._env is None:
            os.environ.pop("AGENTRYKIT_STATE_DIR", None)
        else:
            os.environ["AGENTRYKIT_STATE_DIR"] = self._env
        self.tmp.cleanup()

    def posts(self) -> list[dict]:
        return CH.read(self.root, limit=1000)

    def mem(self, gb, now, some=0.0, full=0.0, disk=100):
        return WD.memguard(self.root, self.cfg, meminfo=meminfo(self.d, gb), psi=psi(self.d, some, full),
                           disk_gb=disk, now=now)


class WhoStalls(unittest.TestCase):
    def test_the_group_that_stalls_most_names_the_chat(self):
        me, real = os.getpid(), L.stalled
        with tempfile.TemporaryDirectory() as t:
            for name, share, pids in (("", 30, ""), ("quiet", 0, "1"), ("run", 30.5, str(me)), ("some", 3, "1")):
                d = Path(t) / name
                d.mkdir(exist_ok=True)
                (d / "memory.pressure").write_text(f"some avg10=40.00 avg60=0.00\nfull avg10={share:.2f} avg60=0.00\n")
                (d / "cgroup.procs").write_text(pids)
            with mock.patch.object(L, "_projects", lambda: [("P", "p-1", "/p")]), \
                    mock.patch.object(L, "_procs_linux", lambda ps: ({me: (1, ["P", "Dev"])}, {})), \
                    mock.patch.object(L, "_pss", lambda pid: 5), mock.patch.object(L, "_program", lambda pid: "x.py"):
                self.assertEqual(real(t), {"project": "P", "root": "/p", "chat": "Dev", "program": "x.py", "share": 30.5})
            with mock.patch.object(L, "_projects", lambda: []), \
                    mock.patch.object(L, "_procs_linux", lambda ps: ({me: (1, None)}, {})):
                self.assertIsNone(real(t))


class MemGuard(Base):
    def test_warn_needs_two_low_readings_then_repost_gap(self):
        self.assertEqual(self.mem(7, 1000), [])            # one dip is not a warning
        self.assertEqual(self.mem(7, 1020), ["mem-warn"])
        self.assertEqual(self.mem(7, 1040), [])            # mem-warn re-posts only after 30 min
        self.assertEqual(self.mem(7, 1020 + 1800), ["mem-warn"])
        self.assertIn("only 7 GB available", self.posts()[-1]["body"])

    def test_back_above_warn_resets_streak(self):
        self.mem(7, 1000)
        self.mem(8, 1020)                                   # >= warn: streak back to 0, but not +1 above: no "normal"
        self.assertEqual(self.mem(7, 1040), [])

    def test_crit_and_recovery_needs_5_min_a_gb_above_warn(self):
        self.assertEqual(self.mem(4, 1000), ["mem-crit"])
        self.assertIn("CRITICAL", self.posts()[-1]["body"])
        self.assertEqual(self.mem(4, 1100), [])             # 10 min repost gap
        self.assertEqual(self.mem(8.9, 1200), [])           # under warn + 1 (no rounding): not yet
        self.assertEqual(self.mem(9, 1220), [])             # at the recover level: the 5 min start
        self.assertEqual(self.mem(9, 1400), [])
        self.assertEqual(self.mem(8.5, 1420), [])           # a dip under it starts the 5 min again
        self.assertEqual(self.mem(9.5, 1440), [])
        self.assertEqual(self.mem(9.5, 1720), [])
        self.assertEqual(self.mem(9.5, 1740), ["mem-ok"])
        self.assertIn("back to normal", self.posts()[-1]["body"])
        self.assertIn("9.5 GB", self.posts()[-1]["body"])
        self.assertEqual(self.mem(4, 1760), ["mem-crit"])   # the last crit was 760 s ago, past the 10 min gap

    def test_repost_limit_survives_recovery(self):
        self.mem(7, 1000)
        self.assertEqual(self.mem(7.5, 1020), ["mem-warn"])
        self.assertIn("only 7.5 GB available", self.posts()[-1]["body"])
        self.mem(10, 1040)
        self.assertEqual(self.mem(10, 1360), ["mem-ok"])
        self.mem(7, 1380)
        self.assertEqual(self.mem(7, 1400), [])             # warned 380 s ago: mem_warn_repost_min still holds
        self.assertEqual(self.mem(7, 1020 + 1800), ["mem-warn"])

    def test_psi_needs_two_readings_and_unreadable(self):
        self.assertEqual(self.mem(20, 1000, some=31), [])   # one pressure reading is not an alarm
        self.assertEqual(self.mem(20, 1020), [])
        self.assertEqual(self.mem(20, 1040, some=31), [])
        self.assertEqual(self.mem(20, 1060, some=31), ["psi"])
        self.assertEqual(self.mem(20, 1680), [])
        self.assertEqual(self.mem(20, 1700, full=5), [])
        self.assertEqual(self.mem(20, 1720, full=5), ["psi"])
        out = WD.memguard(self.root, self.cfg, meminfo=str(self.d / "nope"), psi=str(self.d / "nope"), disk_gb=100,
                          now=3000)
        self.assertEqual(out, ["unreadable"])

    def test_a_stall_of_one_run_is_told_to_its_project_only(self):
        os.environ.pop("AGENTRYKIT_STATE_DIR")
        other = self.d / "other"
        other.mkdir()

        def both(gb, now, full):
            a = self.mem(gb, now, full=full)
            return a, WD.memguard(other, self.cfg, meminfo=meminfo(self.d, gb), psi=psi(self.d, 0, full), disk_gb=100,
                                  now=now)
        self.stall = {"project": "o", "root": str(other), "chat": "Dev", "program": "paint.py", "share": 30.0}
        both(20, 1000, 30)
        self.assertEqual(both(20, 1020, 30), ([], ["psi-run"]))
        self.assertIn("paint.py", CH.read(other, limit=9)[-1]["body"])
        self.assertEqual(both(20, 1700, 30), ([], []))              # half an hour between two of them
        self.assertEqual(both(20, 2100, 0), ([], []))
        self.assertEqual(both(20, 2500, 0), ([], []))               # nobody hears "back to normal" either
        both(20, 3000, 60)
        self.stall["share"] = 20.0                                  # not most of it: the machine's own alarm
        self.assertEqual(both(20, 3020, 60), (["psi"], ["psi"]))
        self.stall["share"] = 60.0
        self.assertIn("psi", both(6, 3640, 60)[0])                  # little memory left: everybody

    def test_disk_alarm_is_separate_with_hysteresis(self):
        self.assertEqual(self.mem(20, 1000, disk=7), ["disk-crit"])
        self.assertEqual(self.mem(20, 1700, disk=24), ["disk-warn"])
        self.assertIn("(warns under 25)", self.posts()[-1]["body"])
        self.assertEqual(self.mem(20, 1720, disk=25), [])   # under warn+1: not recovered
        self.assertEqual(self.mem(20, 1740, disk=26), ["disk-ok"])
        self.assertTrue(all(p["from"] == "Memory and disk guard (watchdog)" for p in self.posts()))

    def test_disk_warnings_name_what_must_stay(self):
        f = WD.machine_dir().parent / "disk-keep.txt"
        f.write_text("# never clean up\nDocker images old-bot (last copies).\n\nthe photo folder\n")
        self.mem(20, 1000, disk=24)
        self.assertTrue(self.posts()[-1]["body"].endswith(
            "above 25 GB. NEVER remove: Docker images old-bot (last copies); the photo folder."))
        self.mem(20, 1700, disk=7)
        self.assertIn("NEVER remove: Docker", self.posts()[-1]["body"])

    def test_disk_warning_does_not_repeat_or_flap(self):
        """23-24 GB free for hours, and a post every 10 min woke every chat."""
        self.assertEqual(self.mem(20, 1000, disk=23), ["disk-warn"])
        self.assertEqual(self.mem(20, 1700, disk=24), [])
        self.assertEqual(self.mem(20, 2400, disk=21), [])
        self.assertEqual(self.mem(20, 3100, disk=20), ["disk-warn"])        # 3 GB less than last said
        self.assertEqual(self.mem(20, 3800, disk=27), ["disk-ok"])
        self.assertEqual(self.mem(20, 4500, disk=24), [])                   # flapping round the line: quiet
        self.assertEqual(self.mem(20, 5200, disk=27), [])                   # and no second "back to normal"
        self.assertEqual(self.mem(20, 5900, disk=7), ["disk-crit"])         # CRITICAL is never held back
        self.assertEqual(self.mem(20, 3100 + 6 * 3600, disk=24), ["disk-warn"])

    def test_thresholds_from_settings(self):
        self.cfg["watchdogs"].update(mem_warn_gb=2, mem_crit_gb=1)
        self.assertEqual(self.mem(1.5, 1000), [])
        self.assertEqual(self.mem(0.5, 1020), ["mem-crit"])

    def test_one_reading_per_machine_each_project_posts_it_once(self):
        os.environ.pop("AGENTRYKIT_STATE_DIR")              # each project its own state dir, as on a machine
        other = self.d / "proj2"
        other.mkdir()

        def mem2(gb, now):
            return WD.memguard(other, self.cfg, meminfo=meminfo(self.d, gb), psi=psi(self.d), disk_gb=100, now=now)

        self.mem(7, 1000)
        self.assertEqual(self.mem(7, 1020), ["mem-warn"])
        self.assertEqual(mem2(20, 1025), ["mem-warn"])      # read by the first project; this one only posts it
        self.assertEqual(mem2(20, 1030), [])                 # once
        self.assertEqual(self.mem(7, 1030), [])
        self.assertEqual(len([p for p in CH.read(other, limit=100) if "only 7 GB" in p["body"]]), 1)
        self.assertEqual(len([p for p in self.posts() if "only 7 GB" in p["body"]]), 1)
        self.assertEqual((WD.machine_dir() / "memguard.log").read_text().count("mem-warn"), 1)

    def test_a_late_project_does_not_replay_old_alarms(self):
        os.environ.pop("AGENTRYKIT_STATE_DIR")
        self.assertEqual(self.mem(4, 1000), ["mem-crit"])
        late = self.d / "proj3"
        late.mkdir()
        out = WD.memguard(late, self.cfg, meminfo=meminfo(self.d, 4), psi=psi(self.d), disk_gb=100, now=1300)
        self.assertEqual(out, [])                            # 5 min old is not news; the repost (10 min) will be


class EarlyWarning(Base):
    """About 4 GB left: one line to the top chat of the project whose chat uses the most."""
    def setUp(self):
        super().setUp()
        self.top = self.user(self.root)
        self.cfg["watchdogs"].update(mem_warn_gb=0, mem_crit_gb=0)      # the early line alone
        self.cfg["roles"] = {"assistant": {}, "lead": {}}

    def user(self, root):
        return {"project": "Shop", "root": str(root), "chat": "Shop Developer · T-7", "mem": 13 << 30,
                "program": "vitest", "program_mem": 12 << 30}

    def test_names_the_chat_and_its_program_to_the_top_chat_only(self):
        self.assertEqual(self.mem(4, 1000), [])
        self.assertEqual(self.mem(3.9, 1020), ["mem-early"])
        p = self.posts()[-1]
        self.assertEqual(p["to"], ["assistant"])
        for x in ("3.9 GB", "Shop Developer · T-7", "13.0 GB", "vitest", "12.0 GB", "ak slot run"):
            self.assertIn(x, p["body"])

    def test_repeats_after_15_minutes_or_another_gb(self):
        self.assertEqual(self.mem(3.9, 1000), ["mem-early"])
        self.assertEqual(self.mem(3, 1020), [])
        self.assertEqual(self.mem(2.9, 1040), ["mem-early"])
        self.assertEqual(self.mem(6, 1060), [])
        self.assertEqual(self.mem(3.5, 1080), [], "up and down again inside the 15 minutes is no news")
        self.assertEqual(self.mem(2.9, 1040 + 880), [])
        self.assertEqual(self.mem(2.9, 1040 + 900), ["mem-early"])

    def test_only_the_owning_project_posts(self):
        os.environ.pop("AGENTRYKIT_STATE_DIR")
        other = self.d / "proj2"
        other.mkdir()
        self.top = self.user(other)
        self.assertEqual(self.mem(3, 1000), [])
        self.assertEqual(self.posts(), [])
        out = WD.memguard(other, self.cfg, meminfo=meminfo(self.d, 3), psi=psi(self.d), disk_gb=100, now=1005)
        self.assertEqual(out, ["mem-early"])

    def test_the_alarms_stay_and_nobody_known_or_a_failure_is_silent(self):
        self.cfg["watchdogs"].update(mem_warn_gb=8, mem_crit_gb=5)
        self.assertEqual(self.mem(3, 1000), ["mem-crit", "mem-early"])
        self.top = None
        self.assertEqual(self.mem(1, 1020), [])
        with mock.patch.object(L, "hungriest", side_effect=OSError):
            self.assertEqual(self.mem(1, 1040), [])
        self.top = self.user(self.root)
        self.assertEqual(self.mem(1, 1060), ["mem-early"], "said as soon as it is known")

    def test_zero_turns_it_off(self):
        self.cfg["watchdogs"]["mem_early_gb"] = 0
        self.assertEqual(self.mem(0.5, 1000), [])


class TmpClean(Base):
    """Finished chats' temp folders go under the disk warning line, only when every check passes."""
    def setUp(self):
        super().setUp()
        self.t = os.path.realpath(self.d / "s")
        os.mkdir(self.t)
        self.st = {}

    def mk(self, name, age_h=48, mb=0, git=""):
        d = Path(self.t) / name
        (d / "scratchpad").mkdir(parents=True)
        (d / "scratchpad" / "f").write_bytes(os.urandom(mb << 20))
        if git == "dir":
            (d / "scratchpad" / "repo" / ".git").mkdir(parents=True)
        elif git == "file":
            (d / "scratchpad" / ".git").write_text("gitdir: /elsewhere/.git/worktrees/x\n")
        old = time.time() - age_h * 3600
        for top, dirs, files in os.walk(d, topdown=False):
            for n in dirs + files:
                os.utime(os.path.join(top, n), (old, old))
        os.utime(d, (old, old))
        return str(d)

    def clean(self, procs=frozenset(), tickets="", **cfg):
        self.cfg["watchdogs"].update(cfg)
        return WD.tmp_clean(self.cfg, self.st, time.time(), root=self.t, procs=set(procs), tickets=tickets)

    def test_removes_an_idle_unused_folder_and_posts_once(self):
        d = self.mk("111", mb=2)
        with mock.patch.object(WD, "TMP_POST_BYTES", 1 << 20):
            out = self.clean()
        self.assertFalse(os.path.exists(d))
        self.assertEqual([x[0] for x in out], ["tmp-clean"])
        self.assertIn("removed 1 temp folders of finished chats and test runs", out[0][1])
        self.assertEqual(self.clean(), [])                   # nothing left: no post

    def test_what_a_cut_off_vitest_run_left_goes_too(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        def left(name, *inside, age_h=48):
            for n in inside:
                os.makedirs(os.path.join(tmp, name, n))
            old = time.time() - age_h * 3600
            for top, dirs, _ in os.walk(os.path.join(tmp, name), topdown=False):
                os.utime(top, (old, old))
            return os.path.join(tmp, name)
        gone = left("A1WMaIi6Ft9Rvzuzp-tZ1", "ssr", "web")
        stay = [left("B1WMaIi6Ft9Rvzuzp-tZ1", "ssr", "web", age_h=1), left("C1WMaIi6Ft9Rvzuzp-tZ1", "ssr", "notes"),
                left("short", "ssr", "web"), left("D1WMaIi6Ft9Rvzuzp-tZ1", "web")]
        WD.tmp_clean(self.cfg, self.st, time.time(), root=self.t, procs={stay[3] + "/web/x"}, tickets="", tmp=tmp)
        self.assertFalse(os.path.exists(gone))
        self.assertEqual([d for d in stay if not os.path.isdir(d)], [])

    def test_a_small_clean_up_is_not_posted(self):
        d = self.mk("112", mb=2)
        self.assertEqual(self.clean(), [])
        self.assertFalse(os.path.exists(d))

    def test_every_keep_reason(self):
        recent = self.mk("100", age_h=2)
        used = self.mk("101")
        repo = self.mk("102", git="dir")
        wt = self.mk("103", git="file")
        named = self.mk("104")
        listed = self.mk("105")
        gone = self.mk("1041")                               # 104's prefix in the ticket does not name this one
        out = self.clean(procs={used + "/scratchpad/f", "/home/x"}, tickets=f'{{"body": "see {named}/scratchpad"}}',
                         tmp_clean_keep=[listed + "/"])
        for d in (recent, used, repo, wt, named, listed):
            self.assertTrue(os.path.isdir(d), d)
        self.assertFalse(os.path.exists(gone))
        keeps = [m for kind, m in out if kind == "tmp-keep"]
        self.assertEqual(keeps, [])                          # small folders are kept quietly, git ones too

    @unittest.skipUnless(os.path.isdir("/proc/self"), "needs /proc")
    def test_the_checking_chats_own_folder_and_live_processes(self):
        mine, cwd, gone = self.mk("800"), self.mk("801"), self.mk("802")
        os.environ["AK_TEST_SCRATCH"] = mine + "/scratchpad"
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], cwd=cwd)
        try:
            WD.tmp_clean(self.cfg, self.st, time.time(), root=self.t, tickets="")      # the real /proc
        finally:
            os.environ.pop("AK_TEST_SCRATCH")
            p.kill()
            p.wait()
        self.assertTrue(os.path.isdir(mine))
        self.assertTrue(os.path.isdir(cwd))
        self.assertFalse(os.path.exists(gone))

    def test_idle_hours_setting(self):
        d = self.mk("200", age_h=3)
        self.clean(tmp_clean_idle_h=4)
        self.assertTrue(os.path.isdir(d))
        self.clean(tmp_clean_idle_h=2)
        self.assertFalse(os.path.exists(d))

    def test_symlinks_are_never_followed_or_removed_through(self):
        outside = self.d / "outside"
        outside.mkdir()
        (outside / "keep").write_text("x")
        os.symlink(outside, os.path.join(self.t, "300"))
        d = self.mk("301")
        os.symlink(outside, os.path.join(d, "scratchpad", "link"))
        os.utime(os.path.join(d, "scratchpad", "link"), (0, 0), follow_symlinks=False)
        os.utime(os.path.join(d, "scratchpad"), (0, 0))
        os.utime(d, (0, 0))
        self.clean()
        self.assertTrue((outside / "keep").exists())
        self.assertTrue(os.path.islink(os.path.join(self.t, "300")))
        self.assertFalse(os.path.lexists(d))

    def test_refuses_a_root_reached_through_a_symlink(self):
        d = self.mk("400")
        link = str(self.d / "link")
        os.symlink(self.t, link)
        self.assertEqual(WD.tmp_clean(self.cfg, self.st, time.time(), root=link, procs=set(), tickets=""), [])
        self.assertTrue(os.path.isdir(d))

    def test_unreadable_boards_clean_nothing(self):
        d = self.mk("500")
        orig = WD._open_ticket_text
        WD._open_ticket_text = lambda: 1 / 0
        try:
            self.assertEqual(WD.tmp_clean(self.cfg, self.st, time.time(), root=self.t, procs=set()), [])
        finally:
            WD._open_ticket_text = orig
        self.assertTrue(os.path.isdir(d))

    def test_large_kept_folder_is_said_once(self):
        orig = WD._tree
        WD._tree = lambda d: (0.0, 3 << 30, False)
        try:
            self.mk("600")
            out = self.clean(procs={os.path.join(self.t, "600")})
            self.assertEqual(out, [("tmp-keep", f"**DISK GUARD: kept {self.t}/600** (3 GB): a live process uses it.")])
            self.assertEqual(self.clean(procs={os.path.join(self.t, "600")}), [])
        finally:
            WD._tree = orig

    @unittest.skipUnless(os.path.isdir("/proc/self"), "needs /proc")
    def test_memguard_runs_it_only_under_the_warning_line(self):
        os.environ.pop("AGENTRYKIT_STATE_DIR")
        self.cfg["watchdogs"]["tmp_clean"] = True
        d = self.mk("700")
        orig = WD._open_ticket_text
        WD._open_ticket_text = lambda: ""
        try:
            WD.memguard(self.root, self.cfg, meminfo=meminfo(self.d, 20), psi=psi(self.d), disk_gb=30, now=1000,
                        tmp_root=self.t)
            self.assertTrue(os.path.isdir(d))                # 30 GB free: above 25, nothing removed
            out = WD.memguard(self.root, self.cfg, meminfo=meminfo(self.d, 20), psi=psi(self.d), disk_gb=20,
                              now=time.time(), tmp_root=self.t)
        finally:
            WD._open_ticket_text = orig
        self.assertFalse(os.path.exists(d))
        self.assertEqual(out, ["disk-warn"])                 # an empty folder: removed, not posted


class Renderer(Base):
    def spawn(self, under: Path) -> subprocess.Popen:
        d = under / "ms-playwright" / "chromium-1"
        d.mkdir(parents=True)
        exe = d / "python3"
        shutil.copy(sys.executable, exe)
        return subprocess.Popen([str(exe), "-c", "b = bytearray(64 << 20); import time; time.sleep(60)"],
                                stdin=subprocess.DEVNULL, env={**os.environ, "PYTHONHOME": sys.base_prefix})  # a copied python finds its library

    def test_guarded_only_by_path(self):
        self.assertTrue(WD.is_guarded_exe("/home/u/.cache/ms-playwright/chromium-1/chrome-linux/chrome", ["ms-playwright"]))
        self.assertFalse(WD.is_guarded_exe("/opt/google/chrome/chrome", ["ms-playwright"]))
        self.assertFalse(WD.is_guarded_exe("/x/ms-playwright-ish/chrome", ["ms-playwright"]))
        self.assertFalse(WD.is_guarded_exe("/a/ms-playwright/c", ["ms-playwright"], only_under="/b"))

    @unittest.skipUnless(os.path.isdir("/proc/self"), "needs /proc")
    def test_dry_until_live_after_then_stops(self):
        p = self.spawn(self.d)
        try:
            time.sleep(0.5)
            self.cfg["watchdogs"].update(renderer_gb=0.01, renderer_term_wait_sec=2)
            out = WD.renderer(self.root, self.cfg, only_under=str(self.d))
            self.assertEqual(len(out), 1)
            self.assertTrue(out[0].startswith("DRY"))
            self.assertIsNone(p.poll())
            self.cfg["watchdogs"]["renderer_live_after"] = int(time.time()) + 3600
            self.assertTrue(WD.renderer(self.root, self.cfg, only_under=str(self.d))[0].startswith("DRY"))
            self.cfg["watchdogs"]["renderer_live_after"] = int(time.time()) - 1
            out = WD.renderer(self.root, self.cfg, only_under=str(self.d))
            self.assertTrue(out[0].startswith("STOPPED"), out)
            self.assertIsNotNone(p.wait(5))
            self.assertIn("Renderer guard stopped", self.posts()[-1]["body"])
            self.assertIn("lead", self.posts()[-1]["to"])
        finally:
            if p.poll() is None:
                p.kill()
                p.wait()

    def test_under_limit_is_left_alone(self):
        p = self.spawn(self.d)
        try:
            self.cfg["watchdogs"].update(renderer_gb=4, renderer_live_after=1)
            self.assertEqual(WD.renderer(self.root, self.cfg, only_under=str(self.d)), [])
            self.assertIsNone(p.poll())
        finally:
            p.kill()
            p.wait()


class SiteWatch(Base):
    PAGES = {"https://x.test/privacy.html": (200, "<h1>Privacy Policy</h1>"),
             "https://x.test/app/latest.json": (200, json.dumps({"version": "4.0.12"}))}

    def setUp(self):
        super().setUp()
        self.cfg["watchdogs"]["site_urls"] = ["https://x.test/privacy.html :: privacy policy",
                                              "https://x.test/app/latest.json :: json:version"]
        self.pages = dict(self.PAGES)
        self.calls = 0

    def fetch(self, url):
        self.calls += 1
        return self.pages.get(url, (404, ""))

    def run_(self, now):
        return WD.sitewatch(self.root, self.cfg, fetch=self.fetch, sleep=lambda s: None, now=now)

    def test_checks(self):
        self.assertIsNone(WD.check_url("u", "json:version", lambda u: (200, '{"version": "1.2.3-rc"}')))
        self.assertEqual(WD.check_url("u", "json:version", lambda u: (200, "{")), "200 but not JSON")
        self.assertEqual(WD.check_url("u", "json:version", lambda u: (200, '{"version": "x"}')), "200 but no version")
        self.assertEqual(WD.check_url("u", "", lambda u: (503, "")), "HTTP 503")
        self.assertIn("no 'Terms'", WD.check_url("u", "Terms", lambda u: (200, "hello")))

    def test_all_fine_posts_nothing(self):
        self.assertEqual(self.run_(1000), {})
        self.assertEqual(self.calls, 2)
        self.assertEqual(self.posts(), [])

    def test_blip_is_rechecked(self):
        seq = [(500, ""), self.PAGES["https://x.test/privacy.html"]]
        self.pages["https://x.test/privacy.html"] = None

        def fetch(url):
            return seq.pop(0) if url.endswith("privacy.html") else self.PAGES[url]
        self.assertEqual(WD.sitewatch(self.root, self.cfg, fetch=fetch, sleep=lambda s: None, now=1), {})
        self.assertEqual(self.posts(), [])

    def test_failure_urgent_repost_and_recovery(self):
        self.pages["https://x.test/app/latest.json"] = (200, "<html>")
        self.assertEqual(list(self.run_(1000)), ["https://x.test/app/latest.json"])
        p = self.posts()[-1]
        self.assertTrue(p["urgent"])
        self.assertEqual(sorted(p["to"]), ["assistant", "lead"])
        self.run_(1300)
        self.assertEqual(len(self.posts()), 1)               # same set, inside 2 h
        self.pages["https://x.test/privacy.html"] = (404, "")
        self.run_(1600)
        self.assertEqual(len(self.posts()), 2)               # the set changed
        self.run_(1600 + 7200)
        self.assertEqual(len(self.posts()), 3)               # 2 h later
        self.pages.update(self.PAGES)
        self.run_(9000)
        self.assertIn("recovered", self.posts()[-1]["body"])
        self.assertFalse(self.posts()[-1]["urgent"])

    def test_no_urls_is_off(self):
        self.cfg["watchdogs"]["site_urls"] = []
        self.assertFalse(WD.enabled(self.cfg, "sitewatch"))
        self.assertEqual(self.run_(1), {})


class Recover(Base):
    def setUp(self):
        super().setUp()
        self.ran = []
        self.ok = True

    def cmd(self, c, root, timeout):
        self.ran.append(c)
        return self.ok

    def rec(self, now, key="s1", chats=0):
        return WD.recover(self.root, self.cfg, chats=chats, key=key, now=now, run_cmd=self.cmd, sleep=lambda s: None)

    def test_nothing_while_a_chat_runs(self):
        self.assertEqual(self.rec(1000, chats=2), "")
        self.assertEqual(self.ran, [])

    def test_once_per_session(self):
        self.cfg["watchdogs"].update(recover_command="start-team", recover_after_command="keeper")
        self.assertEqual(self.rec(1000), "recovered")
        self.assertEqual(self.ran, ["start-team", "keeper"])
        self.assertEqual(self.rec(2000), "")
        self.assertIn("Crash recovery", self.posts()[-1]["body"])
        self.assertEqual(self.rec(3000, key="s2"), "recovered")   # a new boot: again

    def test_tries_gap_and_final_post(self):
        self.ok = False
        self.assertEqual(self.rec(1000), "start failed")
        self.assertEqual(self.rec(1100), "")                      # under 9 min
        self.assertEqual(self.rec(1000 + 540), "start failed")
        self.assertEqual(self.posts(), [])
        self.assertEqual(self.rec(1000 + 1080), "start failed")
        self.assertIn("would not start after 3 tries", self.posts()[-1]["body"])
        self.assertEqual(self.rec(1000 + 5000), "")
        self.assertEqual(len(self.ran), 3)

    def test_dry_run_and_default_command(self):
        out = WD.recover(self.root, self.cfg, dry_run=True, chats=3, key="k")
        self.assertIn("-m agentrykit up", out)
        self.assertFalse(WD.enabled(self.cfg, "recover"))         # off unless switched on


class IdleWatch(Base):
    NOW = 1_800_000_000.0

    def iso(self, ago):
        import datetime as dt
        return dt.datetime.fromtimestamp(self.NOW - ago, dt.timezone.utc).isoformat()

    def run_(self, now=None, **kw):
        base = dict(slots_st={}, tickets=[], events=[], gate_running=False, startable=set(), running={})
        base.update(kw)
        return WD.idlewatch(self.root, self.cfg, now=now or self.NOW, **base)

    def test_nothing_is_stuck_news_while_the_login_is_out(self):
        from agentrykit import loginguard as LG
        st = {"heavy": {"holders": [], "waiting": [{"pid": os.getpid(), "waited_sec": 31 * 60, "label": "e2e"}]}}
        with mock.patch.object(LG, "quiet", return_value=True):
            self.assertEqual(self.run_(slots_st=st), "")
        self.assertIn("QUEUE-heavy", self.run_(slots_st=st))     # said as soon as it counts again

    def test_queue_stuck_without_holder(self):
        me = os.getpid()
        st = {"heavy": {"holders": [], "waiting": [{"pid": me, "waited_sec": 31 * 60, "label": "e2e"}]}}
        body = self.run_(slots_st=st)
        self.assertIn("QUEUE-heavy", body)
        self.assertEqual(self.run_(now=self.NOW + 600, slots_st=st), "")      # once per hour
        self.assertEqual(self.posts()[-1]["from"], "Idle watch (watchdog)")

    def test_queue_fine_while_holder_is_young(self):
        me = os.getpid()
        st = {"heavy": {"holders": [{"pid": me, "slot": 1, "held_sec": 600}],
                        "waiting": [{"pid": me, "waited_sec": 40 * 60}]}}
        self.assertEqual(self.run_(slots_st=st), "")

    def test_nomerge_and_gatefail(self):
        dev = [{"id": "T-1", "role": "developer", "status": "in-progress"}]
        ev = [{"kind": "merged", "ts": self.iso(3 * 3600)}, {"kind": "gate_failed", "ts": self.iso(20 * 60)}]
        body = self.run_(tickets=dev, events=ev)
        self.assertIn("NOMERGE", body)
        self.assertIn("GATEFAIL", body)
        ev2 = ev + [{"kind": "gate.end", "ok": True, "ts": self.iso(60)}]
        body = self.run_(now=self.NOW + 4000, tickets=[], events=ev2)
        self.assertNotIn("GATEFAIL", body)

    def test_nomerge_counts_from_the_oldest_claim_and_spares_a_live_worker(self):
        """'no merge for 252 min' posted 1 min after a ticket was claimed into an empty queue."""
        ev = [{"kind": "merged", "ts": self.iso(252 * 60)}]

        def dev(claimed_ago, updated_ago, pane="%5"):
            return [{"id": "T-422", "role": "developer", "status": "in-progress", "updated": self.iso(updated_ago),
                     "claim": {"at": self.iso(claimed_ago), "pane": pane}}]
        # claimed 1 min ago, worker live: quiet
        self.assertEqual(self.run_(tickets=dev(60, 60), events=ev, main_at=None, live_panes={"%5"}), "")
        # claimed 1 min ago, even with its chat gone: under the threshold since the claim
        self.assertEqual(self.run_(tickets=dev(60, 60), events=ev, main_at=None, live_panes=set()), "")
        # claimed 3 h ago, chat live and updated 10 min ago: still working
        self.assertEqual(self.run_(tickets=dev(3 * 3600, 600), events=ev, main_at=None, live_panes={"%5"}), "")
        # claimed 3 h ago, chat gone: stuck, counted from the claim
        body = self.run_(tickets=dev(3 * 3600, 600), events=ev, main_at=None, live_panes=set())
        self.assertIn("NOMERGE", body)
        self.assertIn("no merge to main for 180 min", body)
        # claimed 3 h ago, chat live but silent for 3 h: stuck
        self.assertIn("NOMERGE", self.run_(now=self.NOW + 4000, tickets=dev(3 * 3600 + 4000, 3 * 3600 + 4000),
                                           events=ev, main_at=None, live_panes={"%5"}))

    def test_nomerge_quiet_when_main_moved_a_gate_runs_or_reviews_are_shipped(self):
        """Posted hourly 03:11-06:11 while squash trains merged at 05:02 and 05:53."""
        ev = [{"kind": "merged", "ts": self.iso(5 * 3600)}]
        rev = [{"id": "T-7", "role": "developer", "status": "review"}]
        self.assertIn("NOMERGE", self.run_(tickets=rev, events=ev, shipped=set(), main_at=None))
        # main moved 20 min ago (a train landed outside `ak merge`)
        self.assertEqual(self.run_(now=self.NOW + 4000, tickets=rev, events=ev, shipped=set(),
                                   main_at=self.NOW + 4000 - 1200), "")
        # the only review ticket is already on main
        self.assertEqual(self.run_(now=self.NOW + 8000, tickets=rev, events=ev, shipped={"T-7"}, main_at=None), "")
        # a gate is running: by its slot, or by a gate.start with no end yet
        self.assertEqual(self.run_(now=self.NOW + 12000, tickets=rev, events=ev, shipped=set(), main_at=None,
                                   gate_running=True), "")
        open_ev = ev + [{"kind": "gate.start", "ts": self.iso(600)}]
        self.assertEqual(self.run_(now=self.NOW + 16000, tickets=rev, events=open_ev, shipped=set(), main_at=None,
                                   gate_running=None), "")
        self.assertTrue(WD._gate_open(open_ev))
        self.assertFalse(WD._gate_open(open_ev + [{"kind": "gate.end", "ok": True, "ts": self.iso(60)}]))

    def test_main_moved_at_reads_the_main_tip(self):
        import subprocess
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.root)], check=True)
        env = dict(os.environ, GIT_AUTHOR_DATE="@1700000000 +0000", GIT_COMMITTER_DATE="@1700000000 +0000")
        subprocess.run(["git", "-C", str(self.root), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
                        "--allow-empty", "-m", "x"], check=True, env=env)
        self.assertEqual(WD._main_moved_at(self.root, {}), 1700000000.0)
        self.assertIsNone(WD._main_moved_at(self.root / "nope", {}))

    def test_under_needs_15_minutes(self):
        t = [{"id": "T-2", "role": "qa", "status": "triaged", "owner": "-"},
             {"id": "T-3", "role": "assistant", "status": "triaged"}]
        self.assertEqual(self.run_(tickets=t), "")
        body = self.run_(now=self.NOW + 16 * 60, tickets=t)
        self.assertIn("UNDER-qa", body)
        self.assertNotIn("assistant", body)
        # dispatch would start it: not stuck, and the timer resets
        self.assertEqual(self.run_(now=self.NOW + 90 * 60, tickets=t, startable={"qa"}), "")

    def test_under_quiet_when_dispatch_caps_the_role_or_work_moves(self):
        """'Work is stuck' posted hourly 03:11-07:16 while the gate set the pace and tickets reached review."""
        import datetime as dt
        t = [{"id": f"T-{i}", "role": "developer", "status": "triaged", "owner": "-"} for i in range(3)]
        run = {"developer": 2}
        later = self.NOW + 16 * 60
        # genuinely stuck: 2 of the configured cap running, nothing moves, no gate
        self.run_(tickets=t, running=run, caps={"developer": 8})
        self.assertIn("UNDER-developer", self.run_(now=later, tickets=t, running=run, caps={"developer": 8}))
        # the cap dispatch applies now (gate throughput / review backlog) is used: 2 of 2 is not stuck
        self.assertEqual(self.run_(now=later + 4000, tickets=t, running=run, caps={"developer": 2}), "")
        self.run_(now=later + 8000, tickets=t, running=run, caps={"developer": 8})
        # a gate holds the merge slot: the developer role waits on it
        self.assertEqual(self.run_(now=later + 9000, tickets=t, running=run, caps={"developer": 8}, gate_running=True), "")
        # a developer ticket reached review 20 min ago
        at = dt.datetime.fromtimestamp(later + 12000 - 1200, dt.timezone.utc).isoformat()
        moved = t + [{"id": "T-9", "role": "developer", "status": "review",
                      "notes": [{"at": at, "text": "status in-progress -> review"}]}]
        self.run_(now=later + 11000, tickets=moved, running=run, caps={"developer": 8})
        self.assertEqual(self.run_(now=later + 12000, tickets=moved, running=run, caps={"developer": 8}), "")
        # ... but that was over an hour ago: stuck again after the 15 min wait
        self.run_(now=later + 16000, tickets=moved, running=run, caps={"developer": 8})
        self.assertIn("UNDER-developer", self.run_(now=later + 16000 + 16 * 60, tickets=moved, running=run, caps={"developer": 8}))

    def test_never_stuck_while_the_gate_runs_or_merges_wait_for_it(self):
        """Merges waited 30-96 min behind 20-25 min slim gates; the idle watch called that stuck."""
        me = os.getpid()
        ev = [{"kind": "merged", "ts": self.iso(5 * 3600)}, {"kind": "gate_failed", "ts": self.iso(20 * 60)}]
        rev = [{"id": "T-316", "role": "developer", "status": "review"}]
        t = rev + [{"id": f"T-{i}", "role": "developer", "status": "triaged", "owner": "-"} for i in range(3)]
        kw = dict(tickets=t, events=ev, shipped=set(), main_at=None, running={"developer": 1},
                  caps={"developer": 8}, gate_running=None)
        # nothing holds or waits for the gate: stuck (NOMERGE, GATEFAIL)
        body = self.run_(slots_st={}, **kw)
        self.assertIn("NOMERGE", body)
        self.assertIn("GATEFAIL", body)
        # merges queued for the gate slot (between two gates, or one just starting): progress, UNDER quiet too
        queued = {"gate": {"holders": [], "waiting": [{"pid": me, "waited_sec": 5 * 60, "label": "merge T-316"}]}}
        self.assertEqual(self.run_(now=self.NOW + 4000, slots_st=queued, **kw), "")
        self.assertEqual(self.run_(now=self.NOW + 4000 + 16 * 60, slots_st=queued, **kw), "")
        # a dead waiter is no progress
        dead = {"gate": {"holders": [], "waiting": [{"pid": 2 ** 22 + 7, "waited_sec": 60}]}}
        self.assertIn("NOMERGE", self.run_(now=self.NOW + 8000, slots_st=dead, **kw))
        # one gate after another, the oldest merge waiting 96 min: progress
        busy = {"gate": {"holders": [{"pid": me, "slot": 1, "held_sec": 22 * 60, "label": "merge T-314"}],
                         "waiting": [{"pid": me, "waited_sec": 96 * 60, "label": "merge T-316"}]}}
        self.assertEqual(self.run_(now=self.NOW + 10000, slots_st=busy, **kw), "")
        # a gate held 50 min whose tests run (judged by its work, not its age): running, not QUEUE
        held = {"gate": {"holders": [{"pid": me, "slot": 1, "held_sec": 50 * 60, "label": "merge T-315"}],
                         "waiting": [{"pid": me, "waited_sec": 60 * 60, "label": "merge T-316"}]}}
        self.assertEqual(self.run_(now=self.NOW + 12000, slots_st=held, gate_busy=lambda h: True, **kw), "")
        # ... a holder with no live tests and a quiet gate log is a hung holder: QUEUE-gate
        held["gate"]["holders"][0]["held_sec"] = 61 * 60
        self.assertIn("QUEUE-gate", self.run_(now=self.NOW + 16000, slots_st=held, gate_busy=lambda h: False, **kw))

    def test_gate_holder_stuck_by_work_not_slot_age(self):
        """A train held the gate 92m (starved of CPU) while vitest ran; that is not stuck."""
        me = os.getpid()
        st = {"gate": {"holders": [{"pid": me, "slot": 1, "held_sec": 92 * 60, "label": "merge T-313"}],
                       "waiting": [{"pid": me, "waited_sec": 60 * 60, "label": "merge T-316"}]}}
        self.assertEqual(self.run_(slots_st=st, gate_busy=lambda h: True), "")
        self.assertIn("QUEUE-gate", self.run_(now=self.NOW + 1, slots_st=st, gate_busy=lambda h: False))
        # a young holder is never asked about
        st["gate"]["holders"][0]["held_sec"] = 10 * 60
        self.assertEqual(self.run_(now=self.NOW + 5000, slots_st=st, gate_busy=lambda h: 1 / 0), "")

    def test_gate_holder_busy_by_children_or_log(self):
        logs = WD.state_dir(self.root) / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        parent = subprocess.Popen(["sh", "-c", "sleep 30; :"])
        lone = subprocess.Popen(["sleep", "30"])
        self.addCleanup(lambda: [p.kill() or p.wait() for p in (parent, lone)])
        time.sleep(0.3)
        since = time.time() - 3600
        # live test processes under the holder: busy, whatever its log says
        self.assertTrue(WD.gate_holder_busy(self.root, {"pid": parent.pid, "since_epoch": since}, quiet_s=600))
        # no children, no log: not busy
        h = {"pid": lone.pid, "since_epoch": since}
        self.assertFalse(WD.gate_holder_busy(self.root, h, quiet_s=600))
        # a gate log of this run that grew lately: busy; quiet past quiet_s: not
        log = logs / "gate-train-T-314-1.log"
        log.write_text("vitest running")
        self.assertTrue(WD.gate_holder_busy(self.root, h, quiet_s=600))
        os.utime(log, (time.time() - 700, time.time() - 700))
        self.assertFalse(WD.gate_holder_busy(self.root, h, quiet_s=600))
        # a fresh log from before this holder took the slot is not its run
        os.utime(log, None)
        self.assertFalse(WD.gate_holder_busy(self.root, {"pid": lone.pid, "since_epoch": time.time() + 60}, quiet_s=600))
        self.assertFalse(WD.gate_holder_busy(self.root, {"pid": 0, "since_epoch": time.time() + 60}, quiet_s=600))

    def test_gate_holder_waiting_for_machine_cap_is_busy(self):
        """An ak merge held its project's gate slot 46m while queued for [home] max_gates (two other
        projects held both machine gates): no children, no log yet, but waiting its turn, not stuck."""
        from agentrykit import slots
        lone = subprocess.Popen(["sleep", "30"])
        self.addCleanup(lambda: lone.kill() or lone.wait())
        h = {"pid": lone.pid, "since_epoch": time.time() - 3600}
        self.assertFalse(WD.gate_holder_busy(self.root, h, quiet_s=600))
        q = slots.machine_dir() / "queue" / f"{time.time_ns()}-{lone.pid}.q"
        q.write_text(json.dumps({"pid": lone.pid, "priority": 0, "ts": time.time() - 2700, "label": "agentrykit: gate-T-52"}))
        self.assertTrue(WD.gate_holder_busy(self.root, h, quiet_s=600))
        # someone else queued for the cap does not make this holder busy
        q.unlink()
        (slots.machine_dir() / "queue" / f"{time.time_ns()}-{os.getpid()}.q").write_text(
            json.dumps({"pid": os.getpid(), "priority": 0, "ts": time.time(), "label": "other: gate"}))
        self.assertFalse(WD.gate_holder_busy(self.root, h, quiet_s=600))

    def test_paused_project_is_not_stuck(self):
        """Two projects posted 'Work is stuck' all night after both were paused."""
        q = [{"id": f"T-{i}", "role": "developer", "status": "triaged", "owner": "-"} for i in range(3)]
        dev = q + [{"id": "T-9", "role": "developer", "status": "in-progress"}]
        ev = [{"kind": "merged", "ts": self.iso(5 * 3600)}]
        kw = dict(tickets=dev, events=ev, main_at=None, running={"developer": 0}, caps={"developer": 4})
        self.run_(paused=False, **kw)                                   # UNDER timer starts
        n = len(self.posts())
        self.assertEqual(self.run_(now=self.NOW + 16 * 60, paused=True, **kw), "")
        self.assertEqual(self.run_(now=self.NOW + 90 * 60, paused=True, **kw), "")
        self.assertEqual(len(self.posts()), n)
        # resumed: the UNDER wait starts again, not from before the pause
        self.assertNotIn("UNDER", self.run_(now=self.NOW + 120 * 60, paused=False, **kw))
        self.assertIn("UNDER-developer", self.run_(now=self.NOW + 136 * 60, paused=False, **kw))

    def test_nomerge_quiet_while_merges_are_frozen_says_so_once(self):
        """Main frozen for an RC on purpose, yet NOMERGE posted hourly."""
        from agentrykit import merge as M
        ev = [{"kind": "merged", "ts": self.iso(5 * 3600)}]
        rev = [{"id": "T-7", "role": "developer", "status": "review"},
               {"id": "T-8", "role": "developer", "status": "in-progress"}]
        kw = dict(tickets=rev, events=ev, shipped=set(), main_at=None)
        M.freeze(self.root, "4.0.16 RC")
        body = self.run_(**kw)
        self.assertNotIn("NOMERGE", body)
        self.assertIn("frozen: 4.0.16 RC", body)
        for h in (1, 2, 3):                                     # once, not hourly
            self.assertEqual(self.run_(now=self.NOW + h * 3700, **kw), "")
        # a branch on the freeze's allow-list can still merge: stuck work is still news
        M.freeze(self.root, "4.0.16 RC", allow=["T-7"])
        self.assertIn("NOMERGE", self.run_(now=self.NOW + 5 * 3700, **kw))
        # thawed: it speaks again, and a later freeze is announced afresh
        M.frozen_file(self.root).unlink()
        self.assertIn("NOMERGE", self.run_(now=self.NOW + 7 * 3700, **kw))
        M.freeze(self.root, "again")
        self.assertIn("frozen: again", self.run_(now=self.NOW + 9 * 3700, **kw))

    def test_nomerge_quiet_when_every_open_ticket_is_parked(self):
        ev = [{"kind": "merged", "ts": self.iso(5 * 3600)}]
        tk = [{"id": "T-7", "role": "developer", "status": "parked"}]
        self.assertEqual(self.run_(tickets=tk, events=ev, main_at=None), "")

    def test_all_findings_in_one_post_per_pass_with_dispatch_skip_reason(self):
        """NOMERGE and UNDER each on their own hourly timer posted in pairs at hh:55 and hh:00."""
        q = [{"id": f"T-{i}", "role": "developer", "status": "triaged", "owner": "-"} for i in range(3)]
        dev = q + [{"id": "T-9", "role": "developer", "status": "in-progress"}]
        ev = [{"kind": "merged", "ts": self.iso(5 * 3600)}]
        kw = dict(tickets=dev, events=ev, main_at=None, running={"developer": 2}, caps={"developer": 10},
                  skips={"developer": "the Claude login is at its usage ceiling"}, paused=False)
        n0 = len(self.posts())
        self.assertIn("NOMERGE", self.run_(**kw))                       # UNDER's 15-min wait starts
        body = self.run_(now=self.NOW + 16 * 60, **kw)                  # UNDER is new: one post with both
        self.assertIn("NOMERGE", body)
        self.assertIn("UNDER-developer", body)
        self.assertIn("dispatch skips it: the Claude login is at its usage ceiling", body)
        self.assertEqual(self.run_(now=self.NOW + 61 * 60, **kw), "")   # NOMERGE's own hour is not a second post
        self.assertEqual(self.run_(now=self.NOW + 70 * 60, **kw), "")
        body = self.run_(now=self.NOW + 77 * 60, **kw)                  # an hour after the last post: both again
        self.assertIn("NOMERGE", body)
        self.assertIn("UNDER-developer", body)
        self.assertEqual(len(self.posts()) - n0, 3)

    def test_dry_run_does_not_post(self):
        me = os.getpid()
        st = {"gate": {"holders": [], "waiting": [{"pid": me, "waited_sec": 3600}]}}
        self.assertIn("QUEUE-gate", WD.idlewatch(self.root, self.cfg, now=self.NOW, dry_run=True, slots_st=st,
                                                 tickets=[], events=[], startable=set(), running={}))
        self.assertEqual(self.posts(), [])


class UsageAndSchedule(Base):
    def test_usage_history(self):
        data = {"source": "test", "windows": [{"name": "5h", "used_pct": 42.4}]}
        self.assertIsNone(WD.usage(self.root, self.cfg, read=lambda: None))
        WD.usage(self.root, self.cfg, read=lambda: data)
        rows = WD.history(self.root)
        self.assertEqual(len(rows), 1)
        self.assertIn("5h 42%", WD.history_lines(rows)[0])

    def test_run_due_schedule_and_background(self):
        self.cfg["watchdogs"].update(mem_enabled=False, renderer_enabled=False, idle_enabled=False,
                                     usage_enabled=False, site_urls=["https://x.test/"])
        spawned = []

        class P:
            def __init__(self):
                self.done = None

            def poll(self):
                return self.done
        WD._bg.clear()
        spawn = lambda root, name: spawned.append(name) or P()  # noqa: E731
        self.assertEqual(WD.run_due(self.root, self.cfg, now=1000, spawn=spawn), ["sitewatch"])
        self.assertEqual(WD.run_due(self.root, self.cfg, now=1010, spawn=spawn), [])      # not due
        self.assertEqual(WD.run_due(self.root, self.cfg, now=1400, spawn=spawn), [])      # still running
        WD._bg["sitewatch"].done = 0
        self.assertEqual(WD.run_due(self.root, self.cfg, now=1400, spawn=spawn), ["sitewatch"])
        self.cfg["watchdogs"]["enabled"] = False
        self.assertEqual(WD.run_due(self.root, self.cfg, now=9999, spawn=spawn), [])
        WD._bg.clear()

    def test_status_lines(self):
        lines = WD.status_lines(self.root, self.cfg)
        self.assertEqual(len(lines), 6)
        self.assertIn("dry", lines[1])
        self.assertTrue(lines[3].startswith("recover   off"))


class Wiring(unittest.TestCase):
    def test_every_key_has_a_schema_field_in_the_settings_section(self):
        from agentrykit import config as C
        from agentrykit import settings as S
        import inspect
        import re
        src = inspect.getsource(WD)
        used = set(re.findall(r'\bk\(cfg, "(\w+)"', src)) | {v[0] for v in WD._SCHED.values() if v[0]} | \
            {v[1] for v in WD._SCHED.values()}
        missing = sorted(u for u in used if f"watchdogs.{u}" not in C.SCHEMA)
        self.assertEqual(missing, [])
        self.assertIn("watchdogs", [s[0] for s in S.SECTIONS])
        self.assertIn("watchdogs", C.SECTION_HELP)

    def test_cockpit_entry_and_cli(self):
        from agentrykit import boardpane  # noqa: F401 - registers the entries
        from agentrykit import palette as P
        e = [x for x in P.entries() if x.name == "view.watchdogs"] if hasattr(P, "entries") else \
            [x for x in P._REG.values() if x.name == "view.watchdogs"]
        self.assertEqual(e[0].key, "W")
        kit = str(Path(WD.__file__).resolve().parents[1])
        r = subprocess.run([sys.executable, "-m", "agentrykit", "watchdog", "--help"], capture_output=True, text=True,
                           env=dict(os.environ, PYTHONPATH=kit))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("status", r.stdout)


if __name__ == "__main__":
    unittest.main()
