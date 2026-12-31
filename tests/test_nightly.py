"""Whole test suites once a night, the changed piece's tests by day, a short lane beside the heavy run, and
where the time went."""
import contextlib
import datetime as _dt
import io
import json
import os
import subprocess
import threading
import time
import unittest
from unittest import mock

from agentrykit import maincheck, merge, nightly, registry, slots, worktime
from agentrykit._ccommon import load_config, read_events
from c_helpers import TempRepo, sh
from test_merge_gate_tiers import Base as TierBase
from test_one_heavy_run import Base as QueueBase
from test_one_heavy_run import until

DAY, NIGHT = _dt.datetime(2026, 12, 27, 14, 0), _dt.datetime(2026, 12, 27, 3, 0)


def home(**kw):
    real = registry.home_value
    return mock.patch.object(registry, "home_value", lambda k: kw.get(k, "2-8" if k == "full_test_hours" else real(k)))


def at(now):
    real = nightly.night
    return mock.patch.object(nightly, "night", lambda n=None: real(n or now))


class WhatIsFull(unittest.TestCase):
    def test_whole_suites(self):
        for c in ("pytest", "python3 -m pytest -q", "python3 -m pytest -q tests/", "npx vitest run", "npm test",
                  "npm run test", "./gradlew test", "./gradlew -q check", "bash -c 'cd app && pytest -x'",
                  "npx playwright test", "uv run pytest", "CI=1 npx vitest", "./gradlew connectedAndroidTest",
                  "npx playwright test -c e2e/pw.config.ts", "pytest --ignore tests/test_a.py"):
            self.assertTrue(nightly.is_full({}, c), c)

    def test_a_piece_or_no_test(self):
        for c in ("pytest tests/test_a.py", "pytest -k login", "python3 -m pytest tests/unit/auth", "npx tsc -b",
                  "npx vitest related src/a.ts", "npx vitest run src/a.test.ts", "./gradlew :core:test",
                  "./gradlew test --tests '*Login*'", "./gradlew assembleRelease", "npm run build", "make",
                  "npm test -- src/a.test.ts", "npx playwright test -c e2e/pw.config.ts e2e/a.spec.ts", "./gradlew assembleDebug",
                  "./gradlew connectedDebugAndroidTest -Pandroid.testInstrumentationRunnerArguments.class=a.B", "pytest --collect-only", "echo pytest", "unclosed '"):
            self.assertFalse(nightly.is_full({}, c), c)

    def test_a_script_the_project_names(self):
        cfg = {"commands": {"full_tests": ["bin/gate.sh"]}}
        self.assertTrue(nightly.is_full(cfg, ["bash", "/x/bin/gate.sh"]))
        self.assertFalse(nightly.is_full(cfg, ["bash", "/x/bin/gate-slim.sh"]))

    def test_the_projects_own_command_with_a_named_test_file_is_a_piece(self):
        cfg = {"commands": {"full_tests": ["npm run e2e"]}}
        for c in ("npm run e2e", "npm run e2e -- --headed", "npm run e2e -- -c pw.config.ts", "npm run e2e && npx vitest run src/a.test.ts"):
            self.assertTrue(nightly.is_full(cfg, c), c)
        for c in ("npm run e2e -- e2e/payment.spec.mjs", "cd x && npm run e2e -- e2e/a.spec.ts:12"):
            self.assertFalse(nightly.is_full(cfg, c), c)
        self.assertFalse(nightly.is_full(cfg, ["npm", "run", "e2e", "--", "e2e/payment.spec.mjs"]))


class Hours(unittest.TestCase):
    def test_night_is_named_by_its_first_day(self):
        with home():
            self.assertEqual((nightly.night(DAY), nightly.night(NIGHT)), ("", "2026-12-27"))
        with home(full_test_hours="22-6"):
            self.assertEqual((nightly.night(DAY), nightly.night(NIGHT)), ("", "2026-12-26"))
            self.assertEqual(nightly.night(_dt.datetime(2026, 12, 26, 23)), "2026-12-26")
        with home(full_test_hours=""):
            self.assertEqual((nightly.hours(), nightly.night(NIGHT)), (None, ""))

    def test_the_setting_is_checked(self):
        self.assertEqual(registry._home_parse("full_test_hours", "2-8"), "2-8")
        for bad in ("2", "2-2", "2-24", "night"):
            with self.assertRaises(registry.RegistryError):
                registry._home_parse("full_test_hours", bad)


class Repo(unittest.TestCase):
    cfg_text = '[project]\nname = "a"\n'

    def setUp(self):
        self.r = TempRepo(self.cfg_text)
        self.addCleanup(self.r.cleanup)
        self.root, self.cfg = self.r.root, load_config(self.r.root)

    def merge_something(self):
        sh("git commit -q --allow-empty -m more", self.root)


class OncePerNight(Repo):
    def test_refused_by_day_once_a_night_and_only_after_a_merge(self):
        with home():
            self.assertIn("only at night (02:00 to 08:00)", nightly.refusal(self.root, self.cfg, DAY))
            self.assertEqual(nightly.refusal(self.root, self.cfg, NIGHT), "")
            with at(NIGHT):
                nightly.record(self.root, self.cfg)
            self.merge_something()
            self.assertIn("full run of the night was at", nightly.refusal(self.root, self.cfg, NIGHT))
            self.assertEqual(nightly.refusal(self.root, self.cfg, NIGHT + _dt.timedelta(days=1)), "")
            with at(NIGHT):
                nightly.record(self.root, self.cfg)
            self.assertIn("nothing was merged", nightly.refusal(self.root, self.cfg, NIGHT + _dt.timedelta(days=1)))
        with home(full_test_hours=""):
            self.assertEqual(nightly.refusal(self.root, self.cfg, DAY), "")

    def test_each_suite_once_and_none_after_the_main_check(self):
        with home(), at(NIGHT):
            nightly.record(self.root, self.cfg, suite="vitest")
            self.assertIn("was at", nightly.refusal(self.root, self.cfg, suite="vitest"))
            self.assertEqual(nightly.refusal(self.root, self.cfg, suite="rules"), "")
            self.assertEqual(nightly.refusal(self.root, self.cfg), "")
            nightly.record(self.root, self.cfg)
            self.assertIn("was at", nightly.refusal(self.root, self.cfg, suite="rules"))

    def slot_run(self, *argv, now=DAY):
        import argparse
        p = argparse.ArgumentParser()
        slots.register(p.add_subparsers())
        a = p.parse_args(["slot", "run", *argv])
        err, ran = io.StringIO(), []
        env = {k: v for k, v in os.environ.items() if k not in ("AK_GATE", "AK_FULL_OK")}
        with home(), at(now), contextlib.redirect_stderr(err), mock.patch.object(slots, "repo_root", lambda: self.root), \
                mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(slots, "run_in_slot", lambda *a, **kw: ran.append(kw["full"]) or 0):
            return a.func(a), err.getvalue(), ran

    def test_slot_run_refuses_in_one_line(self):
        rc, err, ran = self.slot_run("--", "pytest", "-q")
        self.assertEqual((rc, ran, len(err.strip().splitlines())), (3, [], 1))
        self.assertEqual(self.slot_run("--", "pytest", "tests/test_a.py")[::2], (0, [False]))
        self.assertEqual(self.slot_run("--", "pytest", "-q", now=NIGHT)[::2], (0, [True]))

    def test_a_reason_lets_it_through_and_is_logged(self):
        self.assertEqual(self.slot_run("--full-ok", "rollback of 1.2", "--", "pytest")[::2], (0, [False]))
        self.assertEqual([e["reason"] for e in read_events(self.root, kind="full_run_ok")], ["rollback of 1.2"])


class NightRun(Repo):
    cfg_text = '[project]\nname = "a"\n[commands]\ngate = "true"\ngate_slim = "true {files}"\n'

    def test_the_full_gate_is_the_nights_run_once(self):
        with home():
            self.assertEqual(maincheck.command(self.root, self.cfg), "true")
            with at(DAY):
                self.assertFalse(maincheck.due(self.root, self.cfg))
                self.assertIsNone(maincheck.check_now(self.root, self.cfg))
            with at(NIGHT):
                self.assertEqual(maincheck.check_now(self.root, self.cfg)["result"], "green")
                self.merge_something()
                self.assertFalse(maincheck.due(self.root, self.cfg))
        with home(full_test_hours=""):
            self.assertEqual(maincheck.command(self.root, self.cfg), "")

    def test_another_branch_than_main(self):
        self.cfg["commands"]["main_check_branch"] = "next"
        sh("git checkout -q -b next && git commit -q --allow-empty -m next && git checkout -q -", self.root)
        with home(), at(NIGHT):
            self.assertEqual(maincheck.check_now(self.root, self.cfg)["sha"], sh("git rev-parse next", self.root).strip())

    def test_a_run_elsewhere_that_could_not_start_at_night_is_tried_by_day(self):
        self.cfg["commands"].update(main_check="exit 75", main_check_poll="exit 3")
        with home():
            with at(NIGHT):
                self.assertEqual(maincheck.check_now(self.root, self.cfg)["result"], "deferred")
            self.cfg["commands"]["main_check"] = "echo 4711"
            with at(DAY):
                self.assertTrue(maincheck.due(self.root, self.cfg))
                self.assertEqual(maincheck.check_now(self.root, self.cfg)["handle"], "4711")
                self.merge_something()
                self.assertFalse(maincheck.due(self.root, self.cfg))

    def test_a_project_that_starts_it_itself(self):
        self.cfg["commands"]["night_run"] = False
        with home(), at(NIGHT), mock.patch.object(maincheck, "start", side_effect=AssertionError):
            maincheck.night_once(self.root, self.cfg)
            self.merge_something()
            self.assertFalse(maincheck.due(self.root, self.cfg))        # nor after a merge
            self.cfg["commands"]["night_run"] = True
            self.assertTrue(maincheck.due(self.root, self.cfg))

    def test_the_watcher_starts_it_at_night_only(self):
        started = []
        with home(), mock.patch.object(maincheck, "start", lambda r, c=None: started.append(r)):
            with at(DAY):
                maincheck.night_once(self.root, self.cfg)
            self.assertEqual(started, [])
            with at(NIGHT):
                maincheck.night_once(self.root, self.cfg)
                maincheck.night_once(self.root, self.cfg)
        self.assertEqual(started, [self.root])


class RiskyAreas(TierBase):
    extra = '[merge]\narea_tests = ["db/migrations/** => tests/db/*.sql"]'

    def setUp(self):
        super().setUp()
        p = home()
        p.start()
        self.addCleanup(p.stop)
        (self.root / "tests/db").mkdir(parents=True)
        (self.root / "tests/db/rls.sql").write_text("x\n")
        sh("git add -A && git commit -qm base", self.root)

    def land(self, files):
        res = merge.merge_one(self.root, self.wt("T-1", files), cfg=self.cfg)
        self.assertEqual(res.code, merge.OK, res.message)
        return self.runs()

    def test_the_areas_own_tests_run_too(self):
        self.assertEqual(self.land({"db/migrations/1.sql": "x\n"}), ["slim db/migrations/1.sql tests/db/rls.sql"])

    def test_an_area_without_tests_of_its_own_still_gets_the_full_gate(self):
        self.assertEqual(self.land({"db/migrations/1.sql": "x\n", "lib/auth/a.py": "x\n"}), ["full"])

    def test_a_changed_test_in_a_risky_area_runs_itself(self):
        self.assertEqual(self.land({"lib/auth/test_a.py": "x\n"}), ["slim lib/auth/test_a.py"])

    def test_a_deleted_test_in_a_risky_area_gets_the_full_gate(self):
        self.assertEqual(merge.gate_tier(self.root, self.cfg, ["lib/auth/test_a.py", "b.py"], ["b.py"])[0], "full")

    def test_deleting_more_code_than_is_left_gets_the_full_gate(self):
        tier = lambda gone, kept: merge.gate_tier(self.root, self.cfg, gone + kept, kept)[0]  # noqa: E731
        self.assertEqual(tier(["a.py", "b.py"], ["c.sh"]), "full")
        self.assertEqual(tier(["a.py"], ["c.py"]), "slim")
        self.assertEqual(tier(["test_a.py", "test_b.py", "docs/x.md"], ["c.py"]), "slim", "old tests and docs may go")


class ShortLane(QueueBase):
    free, lane = 20.0, 3

    def setUp(self):
        super().setUp()
        real = registry.home_value
        for p in (mock.patch.object(registry, "home_value", lambda k: self.lane if k == "short_lane_min" else real(k)),
                  mock.patch.object(slots, "mem_available_gb", lambda: self.free)):
            p.start()
            self.addCleanup(p.stop)

    def cmd(self, name, secs=0.4):
        return ["sh", "-c", f"echo +{name} >> {self.log}; sleep {secs}; echo -{name} >> {self.log}", "pytest", "test_a.py"]

    def what(self, repo, cmd):
        name = load_config(repo.root)["project"].get("name") or repo.root.name
        return f"{name}: {slots.run_name(cmd)}"

    def short(self, repo, name, secs=0.4):
        cmd = self.cmd(name, secs)
        worktime.note(what=self.what(repo, cmd), secs=1, rc=0)      # it ran before: green and short
        return slots.run_in_slot(repo.root, "heavy", cmd, cfg=load_config(repo.root), label=name)

    def test_a_short_run_goes_beside_the_heavy_one_even_of_the_same_project(self):
        a = self.spawn(self.job, self.a, "big", 2)
        self.assertTrue(until(lambda: "+big" in self.lines()))
        self.assertEqual(self.short(self.a, "small"), 0)
        self.assertNotIn("-big", self.lines())
        a.join(20)
        self.assertEqual([(r["short"], r["rc"]) for r in worktime.rows() if "short" in r], [(True, 0), (False, 0)])

    def test_a_slow_test_file_says_nothing_about_another(self):
        self.assertEqual(slots._what("npx vitest run src/a.test.ts --maxWorkers=2", files=True), "npx vitest run a.test.ts --maxWorkers=2")
        worktime.note(project="a", what="a: npx vitest run a.test.ts", secs=900)
        lane = lambda f: "short" in slots.short_lane(self.a.root, load_config(self.a.root), f"a: npx vitest run {f}")  # noqa: E731
        worktime.note(project="a", what="a: npx vitest run b.test.ts", secs=9, rc=0)
        self.assertEqual((lane("a.test.ts"), lane("b.test.ts"), lane("new.test.ts")), (False, True, False))
        worktime.note(project="a", what="a: npx vitest run a.test.ts", secs=5, rc=1)
        self.assertFalse(lane("a.test.ts"), "red after seconds is not short")
        worktime.note(project="a", what="a: npx vitest run a.test.ts", secs=60, rc=0)
        self.assertTrue(lane("a.test.ts"))

    def test_one_short_run_at_a_time(self):
        self.spawn(self.job, self.a, "big", 3)
        self.assertTrue(until(lambda: "+big" in self.lines()))
        ts = [self.spawn(self.short, r, n) for r, n in ((self.a, "s1"), (self.b, "s2"))]
        for t in ts:
            t.join(20)
        small = [x[0] for x in self.lines() if "s" in x]
        self.assertEqual(small, ["+", "-", "+", "-"])

    def test_closed_while_memory_is_short(self):
        self.free = 5.0
        self.spawn(self.job, self.a, "big", 1)
        self.assertTrue(until(lambda: "+big" in self.lines()))
        self.short(self.b, "small")
        self.assertEqual(self.lines(), ["+big", "-big", "+small", "-small"])

    def test_only_a_successful_run_says_it_is_short(self):
        cfg = load_config(self.a.root)
        lane = lambda: "short" in slots.short_lane(self.a.root, cfg, "a: pytest")  # noqa: E731
        got = [lane()]
        for secs, rc in ((8, 1), (50, 0), (5, 1), (1353, 1), (6, 1), (50, 0)):
            worktime.note(what="a: pytest", secs=secs, rc=rc)
            got.append(lane())
        self.assertEqual(got, [False, False, True, True, False, False, True])

    def test_named_tests_go_in_until_one_run_took_too_long(self):
        cfg = load_config(self.a.root)
        lane = lambda narrow=True: slots.short_lane(self.a.root, cfg, "a: pytest a.py", narrow=narrow)  # noqa: E731
        self.assertEqual((lane()["trial"], "short" in lane(), "short" in lane(False)), (180, True, False))
        worktime.note(what="a: pytest a.py", secs=20, rc=1)
        self.assertEqual(lane()["trial"], 180, "red: still nothing shows how long it takes")
        worktime.note(what="a: pytest a.py", secs=180, rc=124, stopped=True)
        self.assertNotIn("short", lane())
        worktime.note(what="a: pytest a.py", secs=20, rc=1)
        self.assertNotIn("short", lane(), "red after seconds proves nothing")
        worktime.note(what="a: pytest a.py", secs=20, rc=0)
        self.assertEqual(("short" in lane(), "trial" in lane()), (True, False))

    def test_a_red_run_goes_in_again(self):
        self.spawn(self.job, self.a, "big", 3)
        self.assertTrue(until(lambda: "+big" in self.lines()))
        cmd = [*self.cmd("new")[:2], f"echo +new >> {self.log}; exit 1", "pytest", "test_a.py"]
        go = lambda: slots.run_in_slot(self.a.root, "heavy", cmd, cfg=load_config(self.a.root), label="new")  # noqa: E731
        self.assertEqual((go(), go()), (1, 1))
        self.assertEqual(self.lines(), ["+big", "+new", "+new"])

    def test_stopped_at_the_limit_it_starts_again_in_the_normal_line(self):
        self.spawn(self.job, self.a, "big", 3)
        self.assertTrue(until(lambda: "+big" in self.lines()))
        cmd = self.cmd("new", 2)
        real = slots.short_lane
        with mock.patch.object(slots, "short_lane", lambda *a, **k: (r := real(*a, **k)) and {**r, **({"trial": 1} if "trial" in r else {})}):
            t0, seen, turn = time.time(), [], slots.machine_gate
            with mock.patch.object(slots, "machine_gate", lambda *a, **k: seen.append(k["since"]) or turn(*a, **k)):
                self.assertEqual(slots.run_in_slot(self.a.root, "heavy", cmd, cfg=load_config(self.a.root), label="new"), 0)
        self.assertEqual((len(seen), seen[1] - t0 < 0.9), (2, True))        # with the time it queued first
        self.assertGreaterEqual(seen[1], t0)
        self.assertEqual(self.lines(), ["+big", "+new", "-big", "+new", "-new"])
        mine = [r for r in worktime.rows() if "test_a.py" in r["what"] and "+new" in r["what"]]
        self.assertEqual([(r["short"], r["rc"], r.get("stopped")) for r in mine], [(True, 124, True), (False, 0, None)])

    def sent_back(self, **more):
        """A run that the short lane stopped waits on behind a long one, with a limit of 1.2 s: (its exit code, what its
        project was told, seconds until it ended)."""
        self.spawn(self.job, self.a, "big", 6)
        self.assertTrue(until(lambda: "+big" in self.lines()))
        real, told, t0 = slots.short_lane, [], time.monotonic()
        with mock.patch.object(slots, "short_lane", lambda *a, **k: (r := real(*a, **k)) and {**r, **({"trial": 1} if "trial" in r else {})}), \
                mock.patch.object(slots.dayrules, "wait_max_sec", lambda: 1.2), \
                mock.patch.object(slots, "BACK_SEC", more.get("most", 60)), \
                mock.patch.dict(os.environ, {"CLAUDE_PID": str(more.get("chat", os.getpid()))}), \
                mock.patch("agentrykit.sweep.tell_top", lambda root, cfg, body: told.append(body)):
            rc = slots.run_in_slot(self.a.root, "heavy", self.cmd("new", 2), cfg=load_config(self.a.root), label="new")
        return rc, told, time.monotonic() - t0

    def test_sent_back_it_keeps_its_place_until_a_full_turn(self):
        self.assertEqual(self.sent_back()[:2], (0, []))
        self.assertEqual(self.lines(), ["+big", "+new", "-big", "+new", "-new"])

    def test_sent_back_it_gives_up_when_its_chat_is_gone(self):
        chat = subprocess.Popen(["sleep", "2.5"])
        threading.Thread(target=chat.wait, daemon=True).start()
        rc, told, took = self.sent_back(chat=chat.pid)
        self.assertEqual((rc, len(told), took < 5.5, "-new" in self.lines()), (125, 1, True, False))
        self.assertIn('"new"', told[0])
        self.assertIn("the chat that started it is gone", told[0])

    def test_sent_back_it_gives_up_after_the_longest_time(self):
        rc, told, took = self.sent_back(most=3)
        self.assertEqual((rc, len(told), 2.9 < took < 5.5, "-new" in self.lines()), (125, 1, True, False))

    def test_a_type_check_that_states_a_long_limit_goes_in(self):
        self.spawn(self.job, self.a, "big", 3)
        self.assertTrue(until(lambda: "+big" in self.lines()))
        cmd = [*self.cmd("tsc")[:2], f"echo +tsc >> {self.log}", "npx", "tsc", "--noEmit"]
        slots.run_in_slot(self.a.root, "heavy", cmd, cfg=load_config(self.a.root), label="type check", max_hold=20 * 60)
        self.assertEqual(self.lines(), ["+big", "+tsc"])

    def test_scripts_keep_their_names(self):
        name = slots.run_name
        self.assertEqual(name(["bash", "/tmp/s1/pages.sh", "7"]), "bash pages.sh")
        self.assertNotEqual(name(["bash", "-c", "cd /a/web && node one.mjs"]), name(["bash", "-c", "cd /a/web && node two.mjs"]))
        self.assertEqual(name(["npx", "tsc", "--noEmit", "-p", "/wt/T-1/web"]), name(["npx", "tsc", "--noEmit", "-p", "/wt/T-2/web"]))

    def test_a_job_that_asks_for_a_long_time_is_not_short(self):
        self.spawn(self.job, self.a, "big", 3)
        self.assertTrue(until(lambda: "+big" in self.lines()))
        cmd = [*self.cmd("new")[:2], f"echo +new >> {self.log}", "pytest", "test_a.py"]
        slots.run_in_slot(self.a.root, "heavy", cmd, cfg=load_config(self.a.root), label="new", max_hold=45 * 60)
        self.assertEqual(self.lines(), ["+big", "-big", "+new"])

    def test_projects_take_turns_before_priority(self):
        w = lambda p, n, **k: {"project": p, "n": n, "short": True, **k}  # noqa: E731
        ws = [w("a", 1), w("a", 2), w("c", 3, short_why="memory"), w("b", 4), {"project": "d", "n": 5}]
        self.assertEqual([x["n"] for x in slots._short_order(ws, {"a": 100.0, "b": 50.0})], [4, 1, 2])
        self.assertEqual([x["n"] for x in slots._short_order(ws, {"a": 100.0, "b": 150.0})], [1, 2, 4])

    def test_nobody_goes_twice_while_another_waits(self):
        self.spawn(self.job, self.a, "big", 5)
        self.assertTrue(until(lambda: "+big" in self.lines()))
        ts = [self.spawn(self.short, self.a, "a1", 1.5)]
        self.assertTrue(until(lambda: "+a1" in self.lines()))
        for r, n in ((self.a, "a2"), (self.b, "b1")):       # a2 waits longer, b1 is the other project's
            ts.append(self.spawn(self.short, r, n))
            time.sleep(0.3)
        for t in ts:
            t.join(20)
        self.assertEqual([x for x in self.lines() if x[0] == "+"], ["+big", "+a1", "+b1", "+a2"])

    def test_one_that_overstays_goes_on_and_lets_the_next_in(self):
        self.spawn(self.job, self.a, "big", 5)
        self.assertTrue(until(lambda: "+big" in self.lines()))
        with mock.patch.object(slots, "SHORT_MAX_SEC", 1):
            t = self.spawn(self.short, self.a, "long", 4)
            self.assertTrue(until(lambda: "+long" in self.lines()))
            self.assertEqual(self.short(self.b, "next"), 0)
            self.assertNotIn("-long", self.lines())
            self.assertIn("-next", self.lines())
            self.assertNotIn("short", slots.short_lane(self.a.root, load_config(self.a.root), self.what(self.a, self.cmd("long", 4))))
            t.join(20)
        self.assertIn("-long", self.lines())


class WhereTheTimeWent(Repo):
    def test_one_day_of_a_project(self):
        date = _dt.date.today() - _dt.timedelta(days=1)
        base = _dt.datetime.combine(date, _dt.time(12)).astimezone()
        t = lambda m: (base + _dt.timedelta(minutes=m)).astimezone(_dt.timezone.utc).isoformat()  # noqa: E731
        recs = [{"session": "s", "subagent": False, "ts": t(m)} for m in (0, 4, 8, 60, 62)]
        with mock.patch.object(worktime.time, "time", lambda: base.timestamp()):
            worktime.note(project="a", secs=540, wait=600)
            worktime.note(project="a", secs=60, wait=600)
            worktime.note(project="b", secs=999, wait=999)
        events = [{"ts": t(0), "kind": "gate_failed", "tickets": ["T-1"]}, {"ts": t(30), "kind": "merged", "tickets": ["T-1"]},
                  {"ts": t(20), "kind": "main_check_red"}, {"ts": t(50), "kind": "main_check_green"}]
        (worktime._home() / "needs.json").write_text(json.dumps({"needs": [
            {"project": "a", "who": "you", "at": t(0), "closed_at": t(15)},
            {"project": "a", "who": "you", "at": t(10), "closed_at": t(30)},
            {"project": "a", "who": "you", "at": t(3000), "closed_at": t(3100)},
            {"project": "a", "who": "team", "at": t(0), "closed_at": t(300)}]}))
        with mock.patch("agentrykit.tokens.scan", lambda *a, **kw: recs), \
                mock.patch("agentrykit._ccommon.read_events", lambda *a, **kw: events):
            d = worktime.day(self.root, "a", self.cfg, date)
        self.assertEqual(d, {"built": 600, "tests": 600, "slot": 1200, "quick": [1, 600], "person": 1800, "red": 3000, "proof": 0})
        self.assertEqual(worktime.line("a", d), "a: built 0.2 h, tests 0.2 h, waited for a test slot 0.3 h (of it 0.2 h before 1 runs of a minute or less), "
                                                "waited for a person 0.5 h, red until repaired 0.8 h")

    def test_a_run_that_still_waits_counts_up_to_now(self):
        now = time.time()
        queue = [{"project": "a", "ts": now - 600}, {"project": "b", "ts": now - 999}]
        import datetime
        today = datetime.date.today()
        with mock.patch.object(slots, "_machine_waiters", lambda d: queue):
            with mock.patch.object(slots, "machine_dir", lambda: None):
                got = worktime.day(self.root, "a", self.cfg, today)["slot"]
                past = worktime.day(self.root, "a", self.cfg, today - datetime.timedelta(days=3))["slot"]
        midnight = datetime.datetime.combine(today, datetime.time()).timestamp()
        self.assertAlmostEqual(got, min(600, now - midnight), delta=30)
        self.assertEqual(past, 0)

    def test_a_red_nobody_repaired_ends_after_a_day(self):
        red = {"ts": "2026-12-20T10:00:00+00:00", "kind": "gate_failed", "tickets": ["T-1"]}
        self.assertEqual([e - s for s, e in worktime._red([red], worktime._ts("2026-12-27T00:00:00+00:00"))[0]], [86400])

    def test_red_main_ends_with_the_repairs_merge_and_the_wait_for_the_check_stands_apart(self):
        ev = lambda h, kind, **kw: {"ts": f"2026-12-20T{h:02}:00:00+00:00", "kind": kind, **kw}  # noqa: E731
        hours = lambda evs: [[(e - s) / 3600 for s, e in x]  # noqa: E731
                             for x in worktime._red(evs, worktime._ts("2026-12-20T20:00:00+00:00"))]
        evs = [ev(1, "main_check_red"), ev(1, "main_check_ticket", ticket="T-9"), ev(2, "merged", tickets=["T-8"]),
               ev(4, "merged", tickets=["T-9"])]
        self.assertEqual(hours(evs[:3]), [[19], []])                    # another ticket's merge repairs nothing
        self.assertEqual(hours(evs), [[3], [16]])
        self.assertEqual(hours([*evs, ev(9, "main_check_green")]), [[3], [5]])
        self.assertEqual(hours([*evs, ev(9, "main_check_red")]), [[3, 11], [5]])     # it was none: red goes on
        d = {k: 0 for k in ("built", "tests", "slot", "person")} | {"quick": [0, 0], "red": 10800, "proof": 18000}
        self.assertTrue(worktime.line("a", d).endswith("red until repaired 3.0 h, repaired and waiting for the night check 5.0 h"))

    def test_old_turns_are_dropped(self):
        with mock.patch.object(worktime.time, "time", lambda: time.monotonic() * 0 + 1000.0):
            worktime.note(project="a", secs=1)
        worktime.note(project="a", secs=2)
        worktime.prune()
        self.assertEqual([r["secs"] for r in worktime.rows()], [2])
