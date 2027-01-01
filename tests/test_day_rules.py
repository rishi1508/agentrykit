"""Long runs wait for the night, a green commit is not tested twice, a wait ends."""
import argparse
import contextlib
import datetime as _dt
import io
import json
import os
import sys
import threading
import time
import unittest
from unittest import mock

from agentrykit import dayrules, procfs, registry, slots, worktime
from agentrykit._ccommon import read_events
from c_helpers import TempRepo, sh

DAY, NIGHT = _dt.datetime(2026, 12, 28, 14, 0), _dt.datetime(2026, 12, 28, 23, 0)
ON = {"day_run_max_min": 8, "day_run_hours": "8-22", "same_commit_once": 1, "slot_wait_max_min": 60, "one_heavy_run": 1,
      "short_lane_min": 0, "full_test_hours": "", "one_run_in_use_min": 0}


class Base(unittest.TestCase):
    now = DAY

    def setUp(self):
        self.repo = TempRepo()
        self.addCleanup(self.repo.cleanup)
        self.root = self.repo.root
        self.name = slots.cfg_get(slots.load_config(self.root), "project.name", "") or self.root.name
        state = self.root.parent / f"{self.root.name}-xdg"
        self.home = dict(ON)
        real, day = registry.home_value, dayrules.is_day
        env = {k: v for k, v in os.environ.items() if not k.startswith(("AK_", "AGENTRYKIT_"))}
        for p in (mock.patch.dict(os.environ, {**env, "XDG_STATE_HOME": str(state)}, clear=True),
                  mock.patch.object(registry, "home_value", lambda k: self.home.get(k, real(k))),
                  mock.patch.object(dayrules, "is_day", lambda n=None: day(n or self.now)),
                  mock.patch.object(os, "getppid", lambda: 0),       # not the machine's real processes: the suite itself runs under `ak slot run`
                  mock.patch.object(slots, "repo_root", lambda: self.root)):
            p.start()
            self.addCleanup(p.stop)
        old = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, old)

    def ak(self, *argv):
        p = argparse.ArgumentParser()
        slots.register(p.add_subparsers())
        out, err = io.StringIO(), io.StringIO()
        a = p.parse_args(["slot", *argv])
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), mock.patch.object(sys, "argv", ["ak", "slot", *argv]):
            return a.func(a), out.getvalue() + err.getvalue()

    def ran(self, cmd, secs, rc=0, label="x", **kw):
        worktime.note(project=self.name, label=f"{self.name}: {label}", rc=rc, secs=secs, key=dayrules.key(cmd), **kw)

    def list(self):
        return dayrules._load("night-list.json", [])


class ByDay(Base):
    CMD = ["sh", "-c", "touch ran"]

    def start(self, *opts, label="T-12 walk"):
        rc, said = self.ak("run", "--label", label, *opts, "--", *self.CMD)
        did = (self.root / "ran").exists()
        (self.root / "ran").unlink(missing_ok=True)
        return rc, said, did

    def test_one_that_took_too_long_goes_on_the_list(self):
        self.ran(self.CMD, 700, label="T-12 walk")
        rc, said, did = self.start()
        self.assertEqual((rc, did, len(said.strip().splitlines())), (3, False, 1))
        self.assertIn("12 min the last time", said)
        self.assertIn("number 1 on the night list", said)
        self.start()
        self.assertEqual([i["state"] for i in self.list()], ["waiting"])       # the same run keeps its one place

    def test_a_whole_project_may_run_up_to_so_many_minutes(self):
        until = time.strftime("%Y-%m-%d %H:%M", time.localtime(time.time() + 7200))
        with mock.patch("agentrykit._ccommon.repo_root", lambda: self.root), mock.patch("agentrykit.owner.chat_role", lambda: None):
            self.ak("allow", "T-12", "--until", until, "--why", "x")
            self.assertEqual(self.ak("allow", "project", "--until", until, "--why", "x")[0], 2, "it needs --max-min")
            self.assertEqual(self.ak("allow", "project", "--max-min", "20", "--until", until, "--why", "x")[0], 0)
            self.ran(self.CMD, 700, label="T-9 walk")
            self.assertTrue(self.start(label="T-9 walk")[2], "12 minutes")
            self.ran(self.CMD, 1500, label="T-12 walk")
            self.assertFalse(self.start()[2], "25 minutes, although the ticket has an exception of its own")
            self.ak("allow", "project", "--off")
            self.assertTrue(self.start()[2])

    def test_the_same_run_of_another_ticket_counts(self):
        self.ran(self.CMD, 700, label="walk T-7")
        self.assertEqual(self.start(label="walk T-12")[0], 3)
        self.assertEqual(self.start(label="something else T-12")[0], 0)

    def test_a_short_one_starts_whatever_it_states(self):
        self.ran(self.CMD, 700, label="T-12 walk")
        self.ran(self.CMD, 100, label="T-12 walk")
        self.assertEqual(self.start("--max-hold", "30")[::2], (0, True))

    def test_a_red_or_killed_one_that_ended_soon_says_nothing(self):
        self.ran(self.CMD, 700, label="T-12 walk")
        self.ran(self.CMD, 20, rc=1, label="T-12 walk")
        self.ran(self.CMD, 20, rc=None, label="T-12 walk")
        self.assertEqual(self.start()[0], 3)

    def test_a_new_one_goes_by_what_it_states(self):
        self.assertEqual(self.start("--max-hold", "30")[0], 3)
        self.assertEqual(self.start("--max-hold", "8")[::2], (0, True))

    def test_a_run_without_its_command_speaks_for_no_other_test_file(self):         # last night's main check
        cmd = ["npx", "vitest", "run", "new.test.ts"]
        worktime.note(project=self.name, label=f"{self.name}: main check", rc=None, secs=1749)
        self.assertIsNone(dayrules.last_secs(self.name, cmd, "T-12 page tests"))
        worktime.note(project=self.name, label=f"{self.name}: T-9 page tests", rc=0, secs=600)      # the same label: the same run
        self.assertEqual(dayrules.last_secs(self.name, cmd, "T-12 page tests"), 600)
        self.ran(cmd, 20, label="something else")               # its files name it, whatever the label
        self.assertEqual(dayrules.last_secs(self.name, cmd, "T-12 page tests"), 20)

    def test_a_record_from_before_that_lacks_the_command(self):
        worktime.note(project=self.name, label=f"{self.name}: type check T-7", rc=0, secs=90, what="")
        worktime.note(project=self.name, label=f"{self.name}: T-12", rc=0, secs=90, what="")
        self.assertEqual(self.start("--max-hold", "15", label="type check T-12")[0], 0)
        self.assertEqual(self.start("--max-hold", "15", label="T-12")[0], 3)      # a ticket alone says nothing

    def test_at_night_and_when_off_it_starts(self):
        self.ran(self.CMD, 700, label="T-12 walk")
        self.now = NIGHT
        self.assertEqual(self.start()[::2], (0, True))
        self.now = DAY
        self.home["day_run_max_min"] = 0
        self.ran(self.CMD, 700, label="T-12 walk")
        self.assertEqual(self.start()[::2], (0, True))

    def test_an_exception_per_ticket_with_an_end(self):
        self.ran(self.CMD, 700, label="T-12 walk")
        until = time.strftime("%Y-%m-%d %H:%M", time.localtime(time.time() + 3600))
        self.assertEqual(self.ak("allow", "T-12", "--until", "2020-01-01 10:00", "--why", "x")[0], 2)
        with mock.patch("agentrykit._ccommon.repo_root", lambda: self.root), mock.patch("agentrykit.owner.chat_role", lambda: "developer"):
            self.assertEqual(self.ak("allow", "T-12", "--until", until, "--why", "x")[0], 2)
        with mock.patch("agentrykit._ccommon.repo_root", lambda: self.root), mock.patch("agentrykit.owner.chat_role", lambda: None):
            self.assertEqual(self.ak("allow", "T-12", "--until", until, "--why", "x", "--only", "MoneyTest")[0], 0)
            self.assertEqual(self.start()[0], 3)
            self.assertEqual(self.ak("allow", "T-12", "--until", until, "--why", "x")[0], 0)
            self.assertEqual(self.start()[0], 0)
            self.ran(self.CMD, 700, label="T-12 walk")
            self.assertEqual(self.ak("allow", "T-12", "--off")[0], 0)
            self.assertEqual(self.start()[0], 3)

    def test_an_urgent_repair_and_a_gate_start(self):
        self.ran(self.CMD, 700, label="T-12 walk")
        self.assertEqual(self.start("--full-ok", "rollback")[0], 0)
        self.assertEqual([e["why"] for e in read_events(self.root) if e.get("kind") == "day_run_allowed"], ["rollback"])
        self.ran(self.CMD, 700, label="T-12 walk")
        with mock.patch.dict(os.environ, {"AK_GATE": "1"}):
            self.assertEqual(self.start()[0], 0)

    def test_no_password_is_stored(self):
        self.CMD = ["sh", "-c", "DB_PASSWORD=abc touch ran"]
        rc, said, did = self.start("--max-hold", "30")
        self.assertEqual((rc, did, self.list()), (3, False, []))
        self.assertIn("could not go on the night list", said)
        self.CMD = ["true"]
        with mock.patch.dict(os.environ, {"NODE_AUTH_TOKEN": "abc", "NODE_ENV": "test"}):
            self.start("--max-hold", "30")
        self.assertEqual(self.list()[0]["env"].get("NODE_ENV"), "test")
        self.assertNotIn("abc", json.dumps(self.list()))


class AtNight(Base):
    def put(self, *argv, label="T-12 walk"):
        dayrules.put(self.root, {}, list(argv), cmd=list(argv), label=label, why="long")

    def test_the_list_is_worked_off(self):
        self.put("sh", "-c", "touch one")
        self.put("false", label="T-13 b")
        self.now = NIGHT
        with mock.patch.object(dayrules, "_post") as post, mock.patch.object(dayrules, "board_note") as note:
            dayrules.work(self.root)
        self.assertTrue((self.root / "one").exists())
        self.assertEqual([(i["state"], i["result"]) for i in self.list()], [("done", "green"), ("failed", "exit 1")])
        self.assertEqual([c.args[1] for c in note.call_args_list], ["T-12", "T-13"])
        self.assertIn("2 long run(s)", post.call_args.args[1])

    def test_nothing_starts_by_day(self):
        self.put("sh", "-c", "touch one")
        dayrules.work(self.root)
        self.assertEqual((self.list()[0]["state"], (self.root / "one").exists()), ("waiting", False))
        with mock.patch.object(dayrules.subprocess, "Popen") as p:
            dayrules.night_once(self.root, {})
            self.assertFalse(p.called)
            self.now = NIGHT
            dayrules.night_once(self.root, {})
            self.assertTrue(p.called)

    def test_the_projects_own_file_holds_the_list(self):
        self.repo.write_config('[commands]\nnight_list_pause = "qa/FIRST"\n')
        cfg = slots.load_config(self.root)
        self.put("true")
        self.put("true", label="T-13 b")
        self.now = NIGHT
        (self.root / "qa").mkdir()
        (self.root / "qa/FIRST").touch()
        with mock.patch.object(dayrules.subprocess, "Popen") as p:
            dayrules.night_once(self.root, cfg)
            self.assertFalse(p.called)
        with mock.patch.object(dayrules, "_post"):
            dayrules.work(self.root)
            self.assertEqual([i["state"] for i in self.list()], ["waiting", "waiting"])
            (self.root / "qa/FIRST").unlink()
            one = dayrules._one
            with mock.patch.object(dayrules, "_one", lambda *a: ((self.root / "qa/FIRST").touch(), one(*a))[1]):
                dayrules.work(self.root)        # it came back after the first: the second one waits
        self.assertEqual([i["state"] for i in self.list()], ["done", "waiting"])

    def test_one_whose_turn_comes_by_day_waits_for_the_next_night(self):
        with mock.patch.dict(os.environ, {"AK_NIGHT_LIST": "1"}):
            rc, said = self.ak("run", "--label", "T-12", "--max-hold", "30", "--", "touch", "ran")
        self.assertEqual((rc, (self.root / "ran").exists()), (3, False))
        self.assertIn("day began", said)

    def test_a_runner_that_died_and_a_folder_that_is_gone(self):
        self.put("true")
        self.put("true", label="T-13 b")
        d = self.list()
        d[0].update(state="running", tries=1)
        d[1].update(cwd="/nowhere/at/all")
        dayrules._save("night-list.json", d)
        self.now = NIGHT
        with mock.patch.object(dayrules, "_post"):
            dayrules.work(self.root)
        self.assertEqual([i["state"] for i in self.list()], ["done", "failed"])
        self.assertIn("folder is gone", self.list()[1]["result"])

    def test_the_whole_way(self):
        """Refused by day through the real program, then started by the list with the same command."""
        self.CMD = ["sh", "-c", "touch ran"]
        self.assertEqual(self.ak("run", "--label", "T-12 w", "--max-hold", "30", "--", *self.CMD)[0], 3)
        self.assertEqual(self.list()[0]["argv"], ["ak", "slot", "run", "--label", "T-12 w", "--max-hold", "30", "--", *self.CMD])
        self.assertFalse((self.root / "ran").exists())

    def test_a_wrapper_around_our_command_is_what_starts_again(self):
        ours, lock = ["ak", "slot", "run", "--", "true"], ["sh", "lock.sh", "ak", "slot", "run", "--", "true"]
        up = {30: ["timeout", "60", *lock], 20: lock, 10: ["bash"]}
        with mock.patch.object(os, "getppid", lambda: 20), mock.patch.object(procfs, "parents", lambda: {20: 30, 30: 10}), \
                mock.patch.object(procfs, "read", lambda pid, name: "".join(a + "\0" for a in up[pid]).encode()):
            self.assertEqual(dayrules._outer(ours), lock)
        self.assertEqual(dayrules._outer(ours), ours)

    def test_take_one_off(self):
        self.put("true")
        self.assertEqual(self.ak("night", "--rm", "1")[0], 0)
        self.assertEqual(self.list()[0]["state"], "dropped")
        self.assertEqual(self.ak("night", "--rm", "1")[0], 2)


class Once(Base):
    def setUp(self):
        super().setUp()
        bin_ = self.root.parent / f"{self.root.name}-bin"
        bin_.mkdir(exist_ok=True)
        (bin_ / "pytest").write_text('#!/bin/sh\necho x >> "$COUNT"\nexit ${RESULT:-0}\n')
        (bin_ / "pytest").chmod(0o755)
        self.count = bin_ / "count"
        os.environ.update(PATH=f"{bin_}:{os.environ['PATH']}", COUNT=str(self.count))
        (self.root / "test_a.py").write_text("")
        sh("git add -A && git commit -qm a", self.root)

    def times(self):
        return len(self.count.read_text().splitlines()) if self.count.exists() else 0

    def test_green_on_this_commit_is_shown_not_run(self):
        self.assertEqual(self.ak("run", "--", "pytest", "test_a.py")[0], 0)
        rows = worktime.rows()
        self.assertEqual((len(rows[-1]["commit"]), rows[-1]["unsaved"]), (40, 0))
        worktime.note(**{**{k: v for k, v in rows[-1].items() if k != "at"}, "secs": 30})
        rc, said = self.ak("run", "--", "pytest", "test_a.py")
        self.assertEqual((rc, self.times()), (0, 1), said)
        self.assertIn("already green on this commit", said)
        self.assertEqual((self.ak("run", "--again", "--", "pytest", "test_a.py")[0], self.times()), (0, 2))

    def green(self):
        self.ak("run", "--", "pytest", "test_a.py")
        worktime.note(**{**{k: v for k, v in worktime.rows()[-1].items() if k != "at"}, "secs": 30})

    def test_anything_else_runs(self):
        self.green()
        (self.root / "new.py").write_text("")           # unsaved
        self.ak("run", "--", "pytest", "test_a.py")
        self.assertEqual(self.times(), 2)
        (self.root / "new.py").unlink()
        with mock.patch.dict(os.environ, {"LIVE": "1"}):       # another environment
            self.ak("run", "--", "pytest", "test_a.py")
        self.assertEqual(self.times(), 3)
        sh("git commit -q --allow-empty -m b", self.root)      # another commit
        self.ak("run", "--", "pytest", "test_a.py")
        self.assertEqual(self.times(), 4)

    def test_only_a_plain_test_command(self):
        for c in ("pytest tests/a.py", "npx vitest run a.test.ts", "python3 -m pytest a.py", "./gradlew :app:testDebug --tests A",
                  "nice -n 19 pytest a.py"):
            self.assertTrue(dayrules._only_tests(c.split()), c)
        for c in ("bash x.sh", "./gradlew assembleDebug", "./gradlew test assembleDebug", "npx vitest run -u", "npx playwright test a.spec.ts",
                  "./gradlew connectedDebugAndroidTest", "npm run build", "npx vitest"):
            self.assertFalse(dayrules._only_tests(c.split()), c)
        self.assertFalse(dayrules._only_tests(["sh", "-c", "pytest a.py; rm b"]))


class Waiting(Base):
    def test_a_wait_ends_and_its_reason_is_kept(self):
        self.home["slot_wait_max_min"] = 0.02
        (slots.machine_dir() / "turns.json").write_text(json.dumps({self.name: time.time() + 1}))   # a turn while it waits
        with slots.machine_gate("other", project="other"):
            rc, said = self.ak("run", "--label", "T-12 w", "--", "true")
        self.assertEqual(rc, 125)
        self.assertIn("gave its place up", said)
        r = [r for r in worktime.rows() if "T-12" in r["label"]][-1]
        self.assertEqual((r["rc"], r["secs"], sum(r["waits"].values()) >= 1), (None, 0, True))

    def test_a_project_that_had_no_turn_keeps_its_place(self):
        self.home["slot_wait_max_min"] = 0.02
        got = []
        with slots.machine_gate("other", project="other"):
            t = threading.Thread(target=lambda: got.append(slots.run_in_slot(
                self.root, "heavy", ["true"], cfg=slots.load_config(self.root), label="w")))
            t.start()
            time.sleep(3)
            self.assertEqual(got, [])
        t.join(20)
        self.assertEqual(got, [0])
        with slots.machine_gate("other", project="other"):              # a limit the caller set holds
            self.assertEqual(slots.run_in_slot(self.root, "heavy", ["true"], cfg=slots.load_config(self.root), label="w",
                                               wait_max=0.5), 125)

    def test_switch(self):
        with mock.patch.object(registry, "set_home", lambda k, v: self.home.update({k: int(v)})):
            self.assertIn("(off)", self.ak("day", "off")[1])
            self.assertEqual([self.home[k] for k in dayrules.KEYS], [0, 0, 0])
            self.assertIn("over 8 min", self.ak("day", "on")[1])


if __name__ == "__main__":
    unittest.main()
