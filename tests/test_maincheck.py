"""After merges, the full suite runs on the new main in the background; a red main is flagged at once."""
import time
import unittest

from agentrykit import channel, maincheck, merge, slots, worktree
from agentrykit._ccommon import load_config, read_events
from agentrykit.board import board_for
from c_helpers import TempRepo, sh

# The targeted gate passes each ticket alone; the full check fails when both flags are on main together.
CFG = '''
[commands]
gate = "true"
main_check = "test ! -e a.flag -o ! -e b.flag"
[channel]
enabled = true
[worktree]
dir = "../wt"
'''


class MainCheckTest(unittest.TestCase):
    def setUp(self):
        self.r = TempRepo(CFG)
        self.root = self.r.root
        self.cfg = load_config(self.root)
        self.started = []
        self._start = maincheck.start
        maincheck.start = lambda root, cfg=None: self.started.append(root)

    def tearDown(self):
        maincheck.start = self._start
        self.r.cleanup()

    def land(self, t, name):
        w = worktree.new(self.root, t, cfg=self.cfg)
        self.r.commit_on(w, name, "x\n", msg=f"add {name}")
        res = merge.merge_one(self.root, w, cfg=self.cfg)
        self.assertEqual(res.code, merge.OK, res.message)
        return res.head

    def test_two_green_merges_break_main_together_and_the_check_names_both(self):
        base = sh("git rev-parse main", self.root)
        self.assertEqual(maincheck.check_now(self.root, self.cfg)["result"], "green")
        self.land("T-1", "a.flag")
        head = self.land("T-2", "b.flag")
        self.assertEqual(len(self.started), 2, "each merge starts the check in the background")
        r = maincheck.check_now(self.root, self.cfg)
        self.assertEqual(r["result"], "red")
        self.assertEqual(r["sha"], head)
        self.assertEqual(r["since"], base)
        self.assertEqual(sorted(r["tickets"]), ["T-1", "T-2"])
        ev = [e for e in read_events(self.root) if e["kind"] == "main_check_red"][-1]
        self.assertEqual(sorted(ev["tickets"]), ["T-1", "T-2"])
        self.assertTrue(ev["log"].endswith(".log"))
        posts = [p for p in channel.read(self.root) if p.get("urgent")]
        self.assertTrue(posts and "T-1" in posts[-1]["body"] and "T-2" in posts[-1]["body"]
                        and head[:9] in posts[-1]["body"], posts)
        self.assertIn("red", maincheck.status_line(self.root))
        # batching: nothing new on main -> no second run
        self.assertIsNone(maincheck.check_now(self.root, self.cfg))

    def test_a_green_run_by_hand_clears_the_red_mark(self):
        sh("printf '#!/bin/sh\\ntest ! -e broken\\n' > check.sh; chmod +x check.sh; touch broken; git add -A; git commit -qm red", self.root)
        self.cfg["commands"] = {**self.cfg["commands"], "main_check": "./check.sh"}
        self.assertEqual(maincheck.check_now(self.root, self.cfg)["result"], "red")
        red = maincheck.state(self.root)
        tid = red["red_ticket"]
        run = lambda *cmd: slots.run_in_slot(self.root, "heavy", list(cmd), cfg=self.cfg, cwd=str(self.root))  # noqa: E731
        self.assertEqual(run("./check.sh"), 1)
        board_for(self.root).update(tid, status="done", by="t")
        self.assertIn(f"{tid} is done, no check has run since", maincheck.status_line(self.root))
        sh("git rm -q broken; git commit -qm repaired", self.root)
        fixed = sh("git rev-parse HEAD", self.root)
        self.assertEqual(run("true"), 0)                                        # another command
        self.assertEqual(run("env", "ONLY=1", "./check.sh"), 0)                 # perhaps another check
        (self.root / "new.txt").write_text("x")
        self.assertEqual(run("./check.sh"), 0)                                  # files in no commit
        (self.root / "new.txt").unlink()
        sh("git checkout -q -b side; git commit -q --allow-empty -m side", self.root)
        self.assertEqual(run("./check.sh"), 0)                                  # not on main
        sh("git checkout -q main", self.root)
        self.assertEqual(maincheck.state(self.root), red, "none of these says anything about main")
        self.assertEqual(run("nice", "-n", "19", "./check.sh"), 0)
        st = maincheck.state(self.root)
        self.assertEqual((st["last"]["result"], st["last"]["sha"], st["last_green"]), ("green", fixed, fixed))
        self.assertEqual([e["sha"] for e in read_events(self.root) if e["kind"] == "main_check_green"], [fixed])

    def test_green_records_the_commit(self):
        head = self.land("T-1", "a.flag")
        r = maincheck.check_now(self.root, self.cfg)
        self.assertEqual((r["result"], r["sha"]), ("green", head))
        self.assertEqual(maincheck.state(self.root)["last_green"], head)
        self.assertIn("green", maincheck.status_line(self.root))
        self.assertNotIn("main-check", sh("git worktree list", self.root), "its checkout is removed")

    def test_off_by_default(self):
        self.cfg["commands"] = {**self.cfg["commands"], "main_check": ""}
        self.land("T-1", "a.flag")
        self.assertEqual(self.started, [])
        self.assertIsNone(maincheck.check_now(self.root, self.cfg))

    def test_the_background_runner_checks_the_newest_main(self):
        head = self.land("T-1", "a.flag")
        self._start(self.root, self.cfg)   # the real detached runner
        import time
        end = time.monotonic() + 30
        while time.monotonic() < end and (maincheck.state(self.root).get("last") or {}).get("sha") != head:
            time.sleep(0.2)
        self.assertEqual(maincheck.state(self.root)["last"]["sha"], head)
        end = time.monotonic() + 10
        while time.monotonic() < end and maincheck.busy(self.root):
            time.sleep(0.1)
        self.assertFalse(maincheck.busy(self.root))

    def test_every_n_merges(self):
        """commands.main_check_every = 2 starts the check on every second merge since the last checked commit."""
        self.cfg["commands"] = {**self.cfg["commands"], "main_check_every": 2}
        maincheck.check_now(self.root, self.cfg)
        self.land("T-1", "a.flag")
        self.assertEqual(self.started, [])
        self.assertFalse(maincheck.due(self.root, self.cfg))
        self.land("T-2", "c.flag")
        self.assertEqual(len(self.started), 1)
        maincheck.check_now(self.root, self.cfg)
        self.assertFalse(maincheck.due(self.root, self.cfg))

    def test_red_files_one_board_ticket_and_notes_on_it_while_open(self):
        from agentrykit.board import board_for
        self.land("T-1", "a.flag")
        self.land("T-2", "b.flag")
        r = maincheck.check_now(self.root, self.cfg)
        b = board_for(self.root)
        reds = [t for t in b.all() if t["title"] == "main check red"]
        self.assertEqual(len(reds), 1)
        t = reds[0]
        self.assertEqual((t["role"], t["priority"]), ("developer", "P1"))
        self.assertIn("T-1", t["details"])
        self.assertIn("T-2", t["details"])
        self.assertIn(r["log"], t["details"])
        self.land("T-3", "c.flag")              # still red: a note, no second ticket
        maincheck.check_now(self.root, self.cfg)
        reds = [x for x in b.all() if x["title"] == "main check red"]
        self.assertEqual(len(reds), 1)
        self.assertTrue(any("main check red at" in n.get("text", "") for n in reds[0]["notes"]), reds[0]["notes"])
        b.update(t["id"], status="done", by="the owner")
        self.land("T-4", "d.flag")              # the old one is done: red again is a new ticket
        maincheck.check_now(self.root, self.cfg)
        self.assertEqual(len([x for x in b.all() if x["title"] == "main check red"]), 2)


    def test_exit_75_is_deferred_never_red_and_tried_again(self):
        """A main check printed "not started: PROD pipeline 100200 is running" and exited;
        the kit posted main red and filed a ticket for a check that never ran."""
        self.cfg["commands"] = {**self.cfg["commands"], "main_check": "echo not started: PROD pipeline running; exit 75"}
        self.land("T-1", "a.flag")
        r = maincheck.check_now(self.root, self.cfg)
        self.assertEqual(r["result"], "deferred")
        kinds = [e["kind"] for e in read_events(self.root)]
        self.assertIn("main_check_deferred", kinds)
        self.assertNotIn("main_check_red", kinds)
        self.assertFalse([p for p in channel.read(self.root) if p.get("urgent")])
        self.assertNotEqual((maincheck.state(self.root).get("last") or {}).get("sha"), r["sha"], "not recorded as checked")
        self.cfg["commands"] = {**self.cfg["commands"], "main_check": "true"}
        self.assertEqual(maincheck.check_now(self.root, self.cfg)["result"], "green", "the next trigger tries again")

    def test_the_background_runner_stops_on_deferred_instead_of_looping(self):
        from unittest import mock
        calls = []
        with mock.patch.object(maincheck, "due", return_value=True), \
                mock.patch.object(maincheck, "command", return_value="x"), \
                mock.patch.object(maincheck, "check_now",
                                  side_effect=lambda r, c: calls.append(1) or {"result": "deferred"}):
            maincheck.run(self.root)
        self.assertEqual(len(calls), 1)


    def posts(self, urgent=None):
        return [p["body"] for p in channel.read(self.root)
                if p.get("from") == "ak main check" and (urgent is None or bool(p.get("urgent")) == urgent)]

    def test_a_deferral_posts_once_per_reason_and_main_is_remembered_unchecked(self):
        """Every start deferred or failed, nothing was posted, 18 red tests landed unseen."""
        self.cfg["commands"] = {**self.cfg["commands"], "main_check_every": 3,
                                "main_check": "echo not started: pipeline 1 is running; exit 75"}
        first = self.land("T-1", "a.flag")
        self.assertEqual(maincheck.check_now(self.root, self.cfg)["result"], "deferred")
        u = maincheck.state(self.root)["unchecked"]
        self.assertEqual((u["sha"], u["merges"], u["kind"]), (first, 1, "deferred"))
        self.assertIn("pipeline 1 is running", u["reason"])
        self.assertEqual(len(self.posts()), 1)
        self.assertEqual(self.posts(urgent=True), [], "not urgent")
        self.assertIn("pipeline 1 is running", self.posts()[0])
        self.assertIn("(1 merges)", self.posts()[0])
        self.assertIn("main unchecked since", maincheck.status_line(self.root))
        self.land("T-2", "c.flag")       # the same reason (another pipeline id): no second post
        self.cfg["commands"]["main_check"] = "echo not started: pipeline 22 is running; exit 75"
        maincheck.check_now(self.root, self.cfg)
        u = maincheck.state(self.root)["unchecked"]
        self.assertEqual((u["sha"], u["merges"]), (first, 2), "since the first unchecked commit")
        self.assertEqual(len(self.posts()), 1)
        self.cfg["commands"]["main_check"] = "echo not started: push failed; exit 75"    # a new reason: posted
        maincheck.check_now(self.root, self.cfg)
        self.assertEqual(len(self.posts()), 2)
        self.assertIn("push failed", self.posts()[-1])
        self.assertIn("(2 merges)", self.posts()[-1])
        self.assertEqual(self.posts(urgent=True), [])
        self.cfg["commands"]["main_check"] = "true"             # a result clears it
        self.assertEqual(maincheck.check_now(self.root, self.cfg)["result"], "green")
        self.assertNotIn("unchecked", maincheck.state(self.root))
        self.assertNotIn("unchecked", maincheck.status_line(self.root))
        self.land("T-3", "d.flag")       # the next problem posts again
        self.cfg["commands"]["main_check"] = "echo not started: push failed; exit 75"
        maincheck.check_now(self.root, self.cfg)
        self.assertEqual(len(self.posts()), 3)
        self.assertEqual(maincheck.state(self.root)["unchecked"]["merges"], 1, "merges since the green check")

    def test_unchecked_past_twice_every_merges_escalates_once_urgent(self):
        self.cfg["commands"] = {**self.cfg["commands"], "main_check": "echo not started: no VPN; exit 75"}
        self.land("T-1", "a.flag")
        maincheck.check_now(self.root, self.cfg)
        self.assertEqual(self.posts(urgent=True), [])
        self.land("T-2", "c.flag")       # main_check_every 1: 2 merges unchecked
        maincheck.check_now(self.root, self.cfg)
        urgent = self.posts(urgent=True)
        self.assertEqual(len(urgent), 1)
        self.assertIn("unchecked", urgent[0])
        self.assertIn("2 merges", urgent[0])
        self.assertIn("no VPN", urgent[0])
        self.land("T-3", "d.flag")
        maincheck.check_now(self.root, self.cfg)
        self.assertEqual(len(self.posts(urgent=True)), 1, "once")

    def test_the_ticker_retries_a_deferral_and_escalates_after_12_hours(self):
        import time
        self.cfg["commands"] = {**self.cfg["commands"], "main_check": "echo not started: release running; exit 75"}
        self.land("T-1", "a.flag")
        self.started.clear()
        maincheck.check_now(self.root, self.cfg)
        t = time.time()
        maincheck.unchecked_once(self.root, self.cfg, at=t + 60)
        self.assertEqual(self.started, [], "not within a few minutes")
        maincheck.unchecked_once(self.root, self.cfg, at=t + 400)
        self.assertEqual(self.started, [self.root], "retried on the timer, not only at the next merge")
        maincheck.unchecked_once(self.root, self.cfg, at=t + 450)
        self.assertEqual(len(self.started), 1)
        self.assertEqual(self.posts(urgent=True), [])
        maincheck.unchecked_once(self.root, self.cfg, at=t + 13 * 3600)
        self.assertEqual(len(self.posts(urgent=True)), 1)
        self.assertIn("main unchecked", self.posts(urgent=True)[0])
        maincheck.unchecked_once(self.root, self.cfg, at=t + 14 * 3600)
        self.assertEqual(len(self.posts(urgent=True)), 1, "once")

    def test_a_timeout_posts_once_not_urgent(self):
        self.cfg["commands"] = {**self.cfg["commands"], "main_check": "sleep 30", "gate_timeout_min": 0.02}
        head = self.land("T-1", "a.flag")
        self.assertEqual(maincheck.check_now(self.root, self.cfg)["result"], "timeout")
        self.assertEqual(maincheck.state(self.root)["unchecked"]["sha"], head)
        self.assertEqual(self.posts(urgent=True), [])
        self.assertEqual(len(self.posts()), 1)
        self.assertIn("timed out", self.posts()[0])


class AsyncMainCheckTest(unittest.TestCase):
    """commands.main_check_poll: main_check starts a run (a CI pipeline) and prints a handle; the watcher polls
    it. A script `poll` answers per handle from files: <handle>.rc holds the exit code to give."""

    def setUp(self):
        self.r = TempRepo(CFG)
        self.root = self.r.root
        self.cfg = load_config(self.root)
        self.dir = self.root.parent / "ci"
        self.dir.mkdir()
        self.n = 0
        self.started = []
        self._start = maincheck.start
        maincheck.start = lambda root, cfg=None: self.started.append(root)
        self.cfg["commands"] = {**self.cfg["commands"],
                                "main_check": f"echo starting; git rev-parse --short HEAD | sed 's/^/h-/' "
                                              f"| tee -a {self.dir}/started",
                                "main_check_poll": f"echo {{handle}} >> {self.dir}/polled; "
                                                   f"exit $(cat {self.dir}/{{handle}}.rc 2>/dev/null || echo 3)"}

    def tearDown(self):
        maincheck.start = self._start
        self.r.cleanup()

    def land(self, name):
        self.n += 1
        w = worktree.new(self.root, f"T-{self.n}", cfg=self.cfg)
        self.r.commit_on(w, name, "x\n", msg=f"add {name}")
        res = merge.merge_one(self.root, w, cfg=self.cfg)
        self.assertEqual(res.code, merge.OK, res.message)
        return res.head

    def answer(self, handle, rc):
        (self.dir / f"{handle}.rc").write_text(f"{rc}\n")

    def poll(self, after_min):
        p = maincheck.state(self.root)["pending"]
        return maincheck.poll_once(self.root, self.cfg, at=p["started"] + after_min * 60)

    def polled(self):
        f = self.dir / "polled"
        return f.read_text().split() if f.exists() else []

    def kinds(self):
        return [e["kind"] for e in read_events(self.root)]

    def reds(self):
        from agentrykit.board import board_for
        return [t for t in board_for(self.root).all() if t["title"] == "main check red"]

    def test_timeout_key_overrides_the_gate_timeout_for_the_main_check_only(self):
        self.assertEqual(maincheck.timeout_min(self.cfg), 60)
        self.cfg["commands"] = {**self.cfg["commands"], "main_check_timeout_min": 240}
        self.assertEqual(maincheck.timeout_min(self.cfg), 240)
        self.cfg["commands"] = {**self.cfg["commands"], "main_check_poll": "", "main_check": "sleep 30",
                                "main_check_timeout_min": 0, "gate_timeout_min": 0.02}
        self.assertEqual(maincheck.check_now(self.root, self.cfg)["result"], "timeout")
        self.land("a.flag")
        self.cfg["commands"] = {**self.cfg["commands"], "gate_timeout_min": 0.01, "main_check_timeout_min": 1}
        self.cfg["commands"]["main_check"] = "sleep 1"
        self.assertEqual(maincheck.check_now(self.root, self.cfg)["result"], "green")

    def test_start_then_poll_green(self):
        head = self.land("a.flag")
        r = maincheck.check_now(self.root, self.cfg)
        self.assertEqual((r["result"], r["sha"]), ("pending", head))
        h = r["handle"]
        self.assertTrue(h.startswith("h-"))
        self.assertIn("main_check_started", self.kinds())
        self.assertIn(f"run {h} on {head[:9]} pending", maincheck.status_line(self.root))
        self.assertIsNone(maincheck.poll_once(self.root, self.cfg), "not polled again within a few minutes")
        self.assertEqual(self.polled(), [])
        self.answer(h, 0)
        r = self.poll(6)
        self.assertEqual((r["result"], r["sha"]), ("green", head))
        st = maincheck.state(self.root)
        self.assertEqual(st["last_green"], head)
        self.assertNotIn("pending", st)
        self.assertIn("main_check_green", self.kinds())
        self.assertNotIn("pending", maincheck.status_line(self.root))

    def test_start_then_poll_red_files_the_ticket(self):
        maincheck.check_now(self.root, self.cfg)
        self.answer(maincheck.state(self.root)["pending"]["handle"], 0)
        self.poll(6)
        self.land("a.flag")
        head = self.land("b.flag")
        h = maincheck.check_now(self.root, self.cfg)["handle"]
        self.answer(h, 1)
        r = self.poll(6)
        self.assertEqual((r["result"], r["sha"], sorted(r["tickets"])), ("red", head, ["T-1", "T-2"]))
        self.assertIn("main_check_red", self.kinds())
        reds = self.reds()
        self.assertEqual(len(reds), 1)
        self.assertIn("T-1", reds[0]["details"])

    def test_still_running_then_green(self):
        head = self.land("a.flag")
        h = maincheck.check_now(self.root, self.cfg)["handle"]
        self.assertIsNone(self.poll(6))                       # exit 3: still running
        self.assertEqual(self.polled(), [h])
        self.assertIsNone(self.poll(8), "the next poll waits a few minutes")
        self.assertEqual(self.polled(), [h])
        self.assertNotIn("main_check_poll_error", self.kinds())
        self.answer(h, 0)
        self.assertEqual(self.poll(12)["result"], "green")
        self.assertEqual(maincheck.state(self.root)["last_green"], head)

    def test_poll_error_is_not_red_and_is_retried(self):
        self.land("a.flag")
        h = maincheck.check_now(self.root, self.cfg)["handle"]
        self.answer(h, 7)
        self.assertIsNone(self.poll(6))
        self.assertIn("main_check_poll_error", self.kinds())
        self.assertNotIn("main_check_red", self.kinds())
        self.assertEqual(self.reds(), [])
        self.assertIn("pending", maincheck.state(self.root))
        self.answer(h, 0)
        self.assertEqual(self.poll(12)["result"], "green")

    def test_poll_exit_75_is_deferred_never_red_and_the_next_run_starts_fresh(self):
        """The poll gives the run up (a release pipeline needs the runner): not red, not checked, not pending."""
        first = self.land("a.flag")
        h1 = maincheck.check_now(self.root, self.cfg)["handle"]
        self.answer(h1, 75)
        r = self.poll(6)
        self.assertEqual((r["result"], r["sha"]), ("deferred", first))
        st = maincheck.state(self.root)
        self.assertNotIn("pending", st)
        self.assertNotEqual(st.get("last_green"), first)
        self.assertIn("main_check_deferred", self.kinds())
        self.assertNotIn("main_check_red", self.kinds())
        self.assertNotIn("main_check_poll_error", self.kinds())
        self.assertEqual(self.reds(), [])
        second = self.land("b.flag")
        h2 = maincheck.check_now(self.root, self.cfg)["handle"]
        self.assertNotEqual(h1, h2)
        self.answer(h2, 0)
        r = self.poll(12)
        self.assertEqual((r["result"], r["sha"]), ("green", second))
        self.assertEqual(self.polled(), [h1, h2])

    def test_timeout_is_not_red_and_the_next_run_does_not_report_the_old_one(self):
        """A run given up must not make the next run red for the previous commit."""
        self.cfg["commands"] = {**self.cfg["commands"], "main_check_timeout_min": 30}
        first = self.land("a.flag")
        h1 = maincheck.check_now(self.root, self.cfg)["handle"]
        r = self.poll(31)
        self.assertEqual((r["result"], r["sha"]), ("timeout", first))
        self.assertIn("main_check_timeout", self.kinds())
        self.assertNotIn("main_check_red", self.kinds())
        self.assertNotIn("pending", maincheck.state(self.root))
        self.answer(h1, 1)                                     # the old pipeline ends red later
        second = self.land("b.flag")
        h2 = maincheck.check_now(self.root, self.cfg)["handle"]
        self.assertNotEqual(h1, h2)
        self.answer(h2, 0)
        r = self.poll(6)
        self.assertEqual((r["result"], r["sha"]), ("green", second))
        self.assertEqual(self.polled(), [h1, h2], "one last look before it is given up, never again after")
        self.assertNotIn("main_check_red", self.kinds())
        self.assertEqual(self.reds(), [])

    def test_a_failed_start_is_not_red(self):
        self.cfg["commands"] = {**self.cfg["commands"], "main_check": "echo no VPN; exit 124"}
        self.land("a.flag")
        r = maincheck.check_now(self.root, self.cfg)
        self.assertEqual(r["result"], "could not start")
        self.assertNotIn("main_check_red", self.kinds())
        self.assertNotIn("pending", maincheck.state(self.root))
        posts = [p for p in channel.read(self.root) if p.get("from") == "ak main check"]
        self.assertEqual([p.get("urgent") for p in posts], [False])
        self.assertIn("could not start", posts[0]["body"])
        self.assertIn("no VPN", posts[0]["body"], "the script's last line")
        self.assertIn("could not start", maincheck.status_line(self.root))

    def test_a_start_that_printed_not_started_is_no_handle(self):
        """Exit 0 with "not started" as the last line is a failed start, not a pipeline handle."""
        self.cfg["commands"] = {**self.cfg["commands"], "main_check": "echo main check not started: push failed"}
        self.land("a.flag")
        self.assertEqual(maincheck.check_now(self.root, self.cfg)["result"], "could not start")
        self.assertNotIn("pending", maincheck.state(self.root))
        self.assertIn("push failed", maincheck.state(self.root)["unchecked"]["reason"])

    def test_exit_76_waits_for_the_next_merge(self):
        """A cancelled pipeline: 27 starts on one commit in a morning, each found it again."""
        first = self.land("a.flag")
        h = maincheck.check_now(self.root, self.cfg)["handle"]
        self.answer(h, 76)
        self.started.clear()
        self.assertEqual(self.poll(6)["result"], "deferred")
        self.assertEqual(maincheck.state(self.root)["unchecked"]["sha"], first)
        t = time.time()
        for k in range(1, 5):
            maincheck.unchecked_once(self.root, self.cfg, at=t + k * 400)
        self.assertEqual(self.started, [])
        self.assertFalse(maincheck.due(self.root, self.cfg))
        self.land("b.flag")
        self.assertTrue(maincheck.due(self.root, self.cfg))
        self.assertEqual(self.started, [self.root], "the merge itself starts it")

    def test_exit_76_from_the_start_waits_too_and_75_after_it_retries_again(self):
        self.cfg["commands"] = {**self.cfg["commands"], "main_check": "echo it was cancelled; exit 76"}
        self.land("a.flag")
        self.assertEqual(maincheck.check_now(self.root, self.cfg)["result"], "deferred")
        self.assertFalse(maincheck.due(self.root, self.cfg))
        self.cfg["commands"]["main_check"] = "echo release running; exit 75"
        self.land("b.flag")
        maincheck.check_now(self.root, self.cfg)
        self.assertTrue(maincheck.due(self.root, self.cfg))

    def test_time_without_an_answer_does_not_count(self):
        """The CI server out of reach for hours is not a run of hours."""
        self.cfg["commands"] = {**self.cfg["commands"], "main_check_timeout_min": 30}
        self.land("a.flag")
        h = maincheck.check_now(self.root, self.cfg)["handle"]
        self.assertIsNone(self.poll(10))
        self.answer(h, 2)
        for m in (20, 100, 240):
            self.assertIsNone(self.poll(m))
        self.assertIn("no answer about it since", maincheck.status_line(self.root))
        self.answer(h, 3)
        self.assertIsNone(self.poll(250), "20 min of running")
        self.assertNotIn("no answer", maincheck.status_line(self.root))
        self.assertNotIn("main_check_timeout", self.kinds())
        r = self.poll(262)
        self.assertEqual((r["result"], r["secs"]), ("timeout", 32 * 60))

    def test_no_answer_for_a_day_is_given_up_by_its_name(self):
        self.land("a.flag")
        h = maincheck.check_now(self.root, self.cfg)["handle"]
        self.answer(h, 2)
        self.assertIsNone(self.poll(60))
        self.assertIsNone(self.poll(23 * 60))
        self.assertEqual(self.poll(25 * 60)["result"], "no answer")
        st = maincheck.state(self.root)
        self.assertNotIn("pending", st)
        self.assertIn("no answer about it for 24 h", st["unchecked"]["reason"])
        self.assertNotIn("main_check_timeout", self.kinds())
        self.assertEqual(self.reds(), [])

    def test_a_poll_deferral_or_timeout_leaves_main_unchecked_and_posts(self):
        self.cfg["commands"] = {**self.cfg["commands"], "main_check_timeout_min": 30}
        first = self.land("a.flag")
        h = maincheck.check_now(self.root, self.cfg)["handle"]
        self.answer(h, 75)
        self.poll(6)
        u = maincheck.state(self.root)["unchecked"]
        self.assertEqual((u["sha"], u["kind"]), (first, "deferred"))
        mine = lambda: [p for p in channel.read(self.root)  # noqa: E731
                        if p.get("from") == "ak main check" and not p.get("urgent")]
        self.assertEqual(len(mine()), 1)
        self.land("b.flag")
        maincheck.check_now(self.root, self.cfg)
        self.poll(31)
        u = maincheck.state(self.root)["unchecked"]
        self.assertEqual((u["sha"], u["kind"], u["merges"]), (first, "timeout", 2))
        self.assertEqual(len(mine()), 2)

    def test_a_reused_release_pipeline_handle_is_polled_and_counts_for_the_checked_commit(self):
        """The start may reuse a release pipeline that covers this commit and print release:<id>; the kit
        keeps that handle as it is, passes it to the poll, and records green or red for the commit it checked."""
        self.cfg["commands"] = {**self.cfg["commands"],
                                "main_check": "echo main check: in a release pipeline; echo release:4242"}
        first = self.land("a.flag")
        r = maincheck.check_now(self.root, self.cfg)
        self.assertEqual((r["result"], r["sha"], r["handle"]), ("pending", first, "release:4242"))
        self.answer("release:4242", 0)
        r = self.poll(6)
        self.assertEqual((r["result"], r["sha"]), ("green", first))
        self.assertEqual(self.polled(), ["release:4242"])
        self.assertEqual(maincheck.state(self.root)["last_green"], first)
        head = self.land("b.flag")
        self.answer("release:4242", 1)
        maincheck.check_now(self.root, self.cfg)
        r = self.poll(6)
        self.assertEqual((r["result"], r["sha"], r["tickets"]), ("red", head, ["T-2"]))
        self.assertEqual(len(self.reds()), 1)

    def test_a_red_names_the_run_and_the_commit_it_ran_on_and_main_unchecked(self):
        """A reused pipeline ran on another commit (printed `commit: <sha>`): the red names the run and that
        commit, not main's, and says main's own commit is unchecked; a run on main's commit says nothing more."""
        other = "1dde7c8f1957f6eda4eefaa6d43d7eeb1ff15582"
        self.cfg["commands"] = {**self.cfg["commands"],
                                "main_check": f"echo commit: {other}; echo release:220907"}
        head = self.land("a.flag")
        maincheck.check_now(self.root, self.cfg)
        self.answer("release:220907", 1)
        r = self.poll(6)
        self.assertEqual((r["result"], r["sha"], r["handle"], r["ran_at"]), ("red", head, "release:220907", other))
        line = maincheck.status_line(self.root)
        self.assertIn("last check red at 1dde7c8f1 (run release:220907)", line)
        self.assertIn(f"main {head[:9]} itself is unchecked", line)
        self.assertIn("red at 1dde7c8f1 (run release:220907)", self.reds()[0]["details"])
        ev = [e for e in read_events(self.root) if e["kind"] == "main_check_red"][-1]
        self.assertEqual((ev["handle"], ev["ran_at"]), ("release:220907", other))
        self.cfg["commands"] = {**self.cfg["commands"], "main_check": "echo commit: $(git rev-parse HEAD); echo h-own"}
        head = self.land("b.flag")
        maincheck.check_now(self.root, self.cfg)
        self.answer("h-own", 1)
        self.poll(6)
        line = maincheck.status_line(self.root)
        self.assertIn(f"last check red at {head[:9]} (run h-own)", line)
        self.assertNotIn("unchecked", line)

    def test_exit_75_from_the_start_is_deferred_not_an_error(self):
        self.cfg["commands"] = {**self.cfg["commands"], "main_check": "echo not started; exit 75"}
        self.land("a.flag")
        self.assertEqual(maincheck.check_now(self.root, self.cfg)["result"], "deferred")
        self.assertNotIn("main_check_red", self.kinds())
        self.assertNotIn("pending", maincheck.state(self.root))

    def test_no_second_start_while_pending_and_the_next_covers_the_merges_since(self):
        self.land("a.flag")
        h = maincheck.check_now(self.root, self.cfg)["handle"]
        self.started.clear()
        self.land("b.flag")
        head = self.land("c.flag")
        self.assertEqual(self.started, [], "no start while a run is pending")
        self.assertFalse(maincheck.due(self.root, self.cfg))
        self.assertIsNone(maincheck.check_now(self.root, self.cfg))
        self.assertEqual(len((self.dir / "started").read_text().split()), 1)
        self.answer(h, 0)
        self.poll(6)
        self.assertEqual(self.started, [self.root], "the end of the run starts the next one")
        r = maincheck.check_now(self.root, self.cfg)
        self.assertEqual((r["result"], r["sha"]), ("pending", head))
