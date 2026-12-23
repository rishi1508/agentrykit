"""Emulator kind, kind exclusion, two-tier RAM floor, hold warn -> grace -> stop with a spare list,
merge freeze allow-list, commands.pre_merge, and the cockpit's slots view. Fake jobs only."""
import io
import os
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import boardpane as P
from agentrykit import merge, slots, worktree
from agentrykit._ccommon import load_config, read_events
from c_helpers import TempRepo

CFG = '''
[limits]
kind_exclusions = ["gate+browser", "browser+emulator"]
mem_floor_kinds = ["heavy", "emulator"]
mem_floor_gb = 5
mem_floor_next_gb = 12
heavy_slots = 2
[worktree]
dir = "../wt"
'''


class SlotRulesTest(unittest.TestCase):
    def setUp(self):
        self.r = TempRepo(CFG)
        self.root = self.r.root
        self.cfg = load_config(self.root)

    def tearDown(self):
        self.r.cleanup()

    def test_emulator_is_a_kind_with_its_own_limit(self):
        self.assertIn("emulator", slots.KINDS)
        self.assertEqual(slots.max_hold_sec(self.cfg, "emulator"), 30 * 60)
        self.assertEqual(slots.run_in_slot(self.root, "emulator", "exit 4", cfg=self.cfg), 4)
        self.assertIn("emulator", slots.status(self.root, self.cfg))

    def test_exclusions_are_symmetric(self):
        self.assertEqual(slots.exclusions(self.cfg, "gate"), {"browser"})
        self.assertEqual(slots.exclusions(self.cfg, "browser"), {"gate", "emulator"})
        self.assertEqual(slots.exclusions(self.cfg, "heavy"), set())
        self.assertEqual(slots.exclusions({}, "gate"), set())

    def test_no_browser_beside_a_gate(self):
        with mock.patch.object(slots, "mem_available_gb", return_value=64.0):
            with slots.acquire(self.root, "gate", self.cfg, label="merge T-1"):
                rc = slots.run_in_slot(self.root, "browser", "true", cfg=self.cfg, wait_max=0.6)
                self.assertEqual(rc, 125)
                # heavy is not excluded: it runs beside the gate
                self.assertEqual(slots.run_in_slot(self.root, "heavy", "true", cfg=self.cfg, wait_max=2), 0)
            self.assertEqual(slots.run_in_slot(self.root, "browser", "true", cfg=self.cfg, wait_max=2), 0)

    def test_waiter_says_why(self):
        got = {}

        def peek():
            time.sleep(0.5)
            got["st"] = slots.status(self.root, self.cfg)["browser"]["waiting"]

        with mock.patch.object(slots, "mem_available_gb", return_value=64.0):
            with slots.acquire(self.root, "emulator", self.cfg):
                t = threading.Thread(target=peek)
                t.start()
                slots.run_in_slot(self.root, "browser", "true", cfg=self.cfg, wait_max=1.0)
                t.join()
        self.assertEqual(got["st"][0]["why"], "a emulator job is running")
        self.assertIn("[a emulator job is running]", "\n".join(
            slots.status_lines({"browser": {"slots": 1, "holders": [], "waiting": got["st"]}})))

    def test_two_tier_ram_floor(self):
        self.assertEqual(slots.mem_floor(self.cfg, "heavy", 0), 5)
        self.assertEqual(slots.mem_floor(self.cfg, "heavy", 1), 12)
        self.assertEqual(slots.mem_floor(self.cfg, "browser", 1), 0)    # not a floored kind
        self.assertEqual(slots.mem_floor({"limits": {"mem_floor_gb": 4}}, "heavy", 3), 4)  # no second tier
        with mock.patch.object(slots, "mem_available_gb", return_value=8.0):
            with slots.acquire(self.root, "heavy", self.cfg, wait_max=1):   # 8 >= 5: the first starts
                # the second heavy job (and an emulator) needs 12 GB while one runs
                self.assertEqual(slots.run_in_slot(self.root, "heavy", "true", cfg=self.cfg, wait_max=0.6), 125)
                self.assertEqual(slots.run_in_slot(self.root, "emulator", "true", cfg=self.cfg, wait_max=0.6), 125)
        with mock.patch.object(slots, "mem_available_gb", return_value=13.0):
            with slots.acquire(self.root, "heavy", self.cfg, wait_max=1):
                self.assertEqual(slots.run_in_slot(self.root, "heavy", "true", cfg=self.cfg, wait_max=2), 0)

    def test_default_floor_is_heavy_only(self):
        r = TempRepo("")
        try:
            cfg = load_config(r.root)
            self.assertEqual(slots.mem_floor(cfg, "heavy", 0), 4)
            self.assertEqual(slots.mem_floor(cfg, "gate", 0), 0)
        finally:
            r.cleanup()


class HoldLimitTest(unittest.TestCase):
    def setUp(self):
        self.r = TempRepo('[limits]\nhold_grace_min = 0\n')
        self.root = self.r.root
        self.cfg = load_config(self.root)

    def tearDown(self):
        self.r.cleanup()

    def kinds(self):
        return [e["kind"] for e in read_events(self.root)]

    def test_warn_then_stop_at_once_without_grace(self):
        rc = slots.run_in_slot(self.root, "heavy", "sleep 30", cfg=self.cfg, max_hold=0.3)
        self.assertEqual(rc, 124)
        k = self.kinds()
        self.assertLess(k.index("slot_overdue"), k.index("slot_timeout"))

    def test_grace_lets_it_finish(self):
        self.cfg["limits"]["hold_grace_min"] = 1          # a minute of grace; the job ends in 1 s
        t0 = time.monotonic()
        rc = slots.run_in_slot(self.root, "heavy", "sleep 1; exit 6", cfg=self.cfg, max_hold=0.3)
        self.assertEqual(rc, 6)
        self.assertLess(time.monotonic() - t0, 10)
        self.assertIn("slot_overdue", self.kinds())
        self.assertNotIn("slot_timeout", self.kinds())

    def test_spared_holder_is_never_stopped(self):
        slots.set_spare(self.root, os.getpid(), True, "release run")
        self.assertIn(os.getpid(), slots.spared(self.root))
        rc = slots.run_in_slot(self.root, "heavy", "sleep 1.2; exit 0", cfg=self.cfg, max_hold=0.3)
        self.assertEqual(rc, 0)
        self.assertIn("slot_spared", self.kinds())
        self.assertNotIn("slot_timeout", self.kinds())
        slots.set_spare(self.root, os.getpid(), False)
        self.assertNotIn(os.getpid(), slots.spared(self.root))

    def test_spare_cli_and_status_flag(self):
        from agentrykit.cli import main
        cwd = os.getcwd()
        try:
            os.chdir(self.root)
            self.assertEqual(main(["slot", "spare", "4242", "--note", "release"]), 0)
            self.assertEqual(slots.spared(self.root), {4242})
            self.assertEqual(main(["slot", "spare", "4242", "--off"]), 0)
            self.assertEqual(slots.spared(self.root), set())
            self.assertEqual(main(["slot", "status"]), 0)
        finally:
            os.chdir(cwd)
        with slots.acquire(self.root, "gate", self.cfg, label="merge T-2"):
            slots.set_spare(self.root, os.getpid())
            h = slots.status(self.root, self.cfg)["gate"]["holders"][0]
            self.assertTrue(h["spared"])
            self.assertIn("spared", "\n".join(slots.status_lines(slots.status(self.root, self.cfg))))


GATE_CFG = '''
[commands]
gate = "true"
pre_merge = "echo {ticket} {branch} >> ../pre_merge.log"
[worktree]
dir = "../wt"
'''


class FreezeAndHookTest(unittest.TestCase):
    def setUp(self):
        self.r = TempRepo(GATE_CFG)
        self.root = self.r.root
        self.cfg = load_config(self.root)

    def tearDown(self):
        self.r.cleanup()

    def wt(self, t):
        w = worktree.new(self.root, t, cfg=self.cfg)
        self.r.commit_on(w, f"{t}.txt", t)
        return w

    def test_allow_list_lets_named_branches_through(self):
        merge.freeze(self.root, "release 4.0.10", ["T-1"])
        self.assertEqual(merge.frozen_allow(self.root), ["T-1"])
        self.assertEqual(merge.is_frozen(self.root), "release 4.0.10")
        self.assertIsNone(merge.is_frozen(self.root, "agentrykit/T-1"))
        res = merge.merge_one(self.root, self.wt("T-1"), cfg=self.cfg)
        self.assertEqual(res.code, merge.OK, res.message)
        w2 = self.wt("T-2")
        self.assertEqual(merge.merge_one(self.root, w2, cfg=self.cfg).code, merge.FROZEN)
        merge.set_allowed(self.root, "agentrykit/T-2")       # a full branch name works too
        self.assertEqual(merge.merge_one(self.root, w2, cfg=self.cfg).code, merge.OK)
        merge.set_allowed(self.root, "T-1", False)
        self.assertEqual(merge.frozen_allow(self.root), ["agentrykit/T-2"])
        self.assertEqual(merge.is_frozen(self.root), "release 4.0.10")   # the reason survives edits

    def test_train_refuses_when_one_is_not_allowed(self):
        self.wt("T-3")
        self.wt("T-4")
        merge.freeze(self.root, "hold", ["T-3"])
        res = merge.merge_train(self.root, ["T-3", "T-4"], cfg=self.cfg)
        self.assertEqual(res.code, merge.FROZEN)
        self.assertIn("T-4", res.message)

    def test_old_plain_freeze_file_still_reads(self):
        merge.frozen_file(self.root).parent.mkdir(parents=True, exist_ok=True)
        merge.frozen_file(self.root).write_text("release week\n")
        self.assertEqual(merge.is_frozen(self.root, "agentrykit/T-9"), "release week")
        self.assertEqual(merge.frozen_allow(self.root), [])
        with self.assertRaises(ValueError):
            merge.frozen_file(self.root).unlink()
            merge.set_allowed(self.root, "T-1")

    def test_freeze_cli_allow(self):
        from agentrykit.cli import main
        cwd = os.getcwd()
        try:
            os.chdir(self.root)
            self.assertEqual(main(["freeze", "on", "rel", "--allow", "T-7"]), 0)
            self.assertEqual(main(["freeze", "allow", "T-8"]), 0)
            self.assertEqual(merge.frozen_allow(self.root), ["T-7", "T-8"])
            self.assertEqual(main(["freeze", "disallow", "T-7"]), 0)
            self.assertEqual(merge.frozen_allow(self.root), ["T-8"])
            self.assertEqual(main(["freeze", "status"]), 0)
            self.assertEqual(main(["freeze", "off"]), 0)
            self.assertEqual(main(["freeze", "allow", "T-8"]), 2)    # nothing frozen
        finally:
            os.chdir(cwd)

    def test_pre_merge_hook_runs_with_ticket_and_branch(self):
        res = merge.merge_one(self.root, self.wt("T-5"), cfg=self.cfg)
        self.assertEqual(res.code, merge.OK, res.message)
        log = (self.r.base / "wt" / "pre_merge.log")
        if not log.exists():                       # cwd is the worktree; ../ is the worktrees' folder
            log = next(self.r.base.rglob("pre_merge.log"))
        self.assertEqual(log.read_text().split(), ["T-5", "agentrykit/T-5"])

    def test_pre_merge_failure_does_not_block(self):
        self.cfg["commands"]["pre_merge"] = "exit 9"
        res = merge.merge_one(self.root, self.wt("T-6"), cfg=self.cfg)
        self.assertEqual(res.code, merge.OK, res.message)
        self.assertIn("pre_merge_failed", [e["kind"] for e in read_events(self.root)])

    def test_guard_keeps_allow_for_the_lead(self):
        from agentrykit import guard
        src = Path(guard.__file__).read_text()
        self.assertIn('("on", "off", "allow", "disallow")', src)


class CockpitSlotsViewTest(unittest.TestCase):
    INFO = {"frozen": "release", "allow": ["T-1"], "status": {
        "gate": {"slots": 1, "holders": [{"pid": 11, "slot": 0, "held_sec": 300, "label": "merge T-1",
                                          "spared": False}], "waiting": [], "excludes": ["browser"],
                 "max_hold_min": 90},
        "browser": {"slots": 1, "holders": [], "waiting": [{"pid": 12, "priority": 0, "waited_sec": 4,
                                                             "label": "shots", "why": "a gate job is running"}],
                    "excludes": ["gate"], "max_hold_min": 45}}}

    def view(self):
        return P.View(lambda: [], size=lambda: (80, 24), slots=lambda: self.INFO)

    def test_g_opens_the_view_and_shows_holders_waiters_and_freeze(self):
        v = self.view()
        v.key("g")
        text = "\n".join(v.lines())
        self.assertIn("Merges FROZEN: release", text)
        self.assertIn("allowed: T-1", text)
        self.assertIn("merge T-1", text)
        self.assertIn("a gate job is running", text)
        self.assertIn("not beside browser", text)
        for line in P.slot_lines(self.INFO, width=32, height=20):
            self.assertLessEqual(len(line), 32)
        self.assertEqual(v.key("\x1b"), None)
        self.assertEqual(v.mode, "list")

    def test_keys_return_actions_with_the_selected_holder(self):
        v = self.view()
        self.assertIsNone(v.key("x"))          # list mode: x does nothing
        v.key("g")
        self.assertEqual(v.key("x"), "spare")
        self.assertEqual(v.selected()["pid"], 11)
        self.assertEqual(v.key("f"), "freeze")
        self.assertEqual(v.key("+"), "allow")

    def test_help_lists_the_slot_keys(self):
        text = "\n".join(P.help_lines(48, 40))
        self.assertIn("g  slots, merge queue", text)
        self.assertIn("x  spare a holder", text)
        self.assertIn("f +  freeze, allow", text)
        names = [e.name for e in P.palette.search("freeze")]
        self.assertIn("gate.freeze", names)

    def test_actions_do_the_work(self):
        r = TempRepo("")
        try:
            out = io.StringIO()
            P.slot_action(r.root, "spare", {"pid": 77, "label": "x", "spared": False}, input, out)
            self.assertEqual(slots.spared(r.root), {77})
            P.slot_action(r.root, "spare", {"pid": 77, "label": "x", "spared": True}, input, out)
            self.assertEqual(slots.spared(r.root), set())
            answers = iter(["release", "T-3 T-4"])
            P.slot_action(r.root, "freeze", None, lambda _q: next(answers), out)
            self.assertEqual(merge.is_frozen(r.root), "release")
            self.assertEqual(merge.frozen_allow(r.root), ["T-3", "T-4"])
            P.slot_action(r.root, "allow", None, lambda _q: "-T-3", out)
            self.assertEqual(merge.frozen_allow(r.root), ["T-4"])
            P.slot_action(r.root, "freeze", None, lambda _q: "y", out)
            self.assertIsNone(merge.is_frozen(r.root))
            self.assertIn("merges open", out.getvalue())
        finally:
            r.cleanup()


if __name__ == "__main__":
    unittest.main()
