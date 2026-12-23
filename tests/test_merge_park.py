"""A chat whose only step left is its queued merge parks: the merge runs without it, its outcome reaches
the ticket (green -> review, red -> requeued for a fresh chat), and the chat's slot is free for queued tickets."""
import json
import os
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agentrykit import merge, worktree
from agentrykit._ccommon import load_config, state_dir
from agentrykit.board import Board
from c_helpers import TempRepo, sh

CFG = '''
[commands]
gate = "test ! -e BROKEN"
[worktree]
dir = "../wt"
'''


class ParkTest(unittest.TestCase):
    def setUp(self):
        self.r = TempRepo(CFG)
        self.root = self.r.root
        self.cfg = load_config(self.root)
        self.b = Board(self.r.state)
        self.tid = self.b.add("developer", "work")["id"]
        self.b.claim(self.tid, "dev")
        self.w = worktree.new(self.root, self.tid, cfg=self.cfg)
        self.r.commit_on(self.w, "a.txt", "a\n")

    def tearDown(self):
        self.r.cleanup()

    def busy_gate(self):
        d = state_dir(self.root) / "slots" / "gate"
        d.mkdir(parents=True, exist_ok=True)
        (d / "slot-0.json").write_text(json.dumps({"pid": os.getpid(), "since_epoch": time.time()}))

    def test_free_gate_merges_in_the_chat(self):
        park = mock.Mock(return_value="parked")
        res = merge.merge_one(self.root, self.w, cfg=self.cfg, park=park)
        self.assertEqual(res.code, merge.OK, res.message)
        park.assert_not_called()

    def test_busy_gate_parks_instead_of_waiting(self):
        self.busy_gate()
        main = sh("git rev-parse main", self.root)
        res = merge.merge_one(self.root, self.w, cfg=self.cfg, park=lambda: "parked: retire now")
        self.assertEqual(res.code, merge.PARKED)
        self.assertIn("retire", res.message)
        self.assertEqual(sh("git rev-parse main", self.root), main)

    def test_a_refused_park_waits_as_before(self):
        """No ticket on the board to park (park() says None): the merge queues in the chat as it always did."""
        self.busy_gate()
        with mock.patch.object(merge.slots, "acquire", side_effect=merge.slots.NoSlot("waited")) as acq:
            with self.assertRaises(merge.slots.NoSlot):
                merge.merge_one(self.root, self.w, cfg=self.cfg, park=lambda: None)
        acq.assert_called_once()

    def test_park_sets_the_ticket_parked_and_starts_the_merge_detached(self):
        spawn = mock.Mock(return_value=SimpleNamespace(pid=1))
        msg = merge.park_merge(self.root, self.w, self.tid, "tests: 5 passed", spawn=spawn)
        self.assertIn("ak retire", msg)
        t = self.b.get(self.tid)
        self.assertEqual(t["status"], "parked")
        cmd, kw = spawn.call_args[0][0], spawn.call_args[1]
        self.assertEqual(cmd[-7:], ["merge", "--ticket", self.tid, "--no-pre-gate", "--parked-run",
                                    "--note", "tests: 5 passed"])
        self.assertTrue(kw["start_new_session"])
        self.assertEqual(kw["env"]["AGENTRYKIT_TICKET"], self.tid)

    def test_park_of_a_ticket_not_on_the_board_is_refused(self):
        self.assertIsNone(merge.park_merge(self.root, self.w, "T-404", spawn=mock.Mock()))

    def park(self):
        self.b.update(self.tid, status="parked", note="parked (waiting on its queued merge)")

    def test_green_parked_merge_puts_the_ticket_in_review(self):
        self.park()
        merge.finish_parked(self.root, self.tid, merge.Result(merge.OK, "merged", head="abc123"), "tests: 5 passed")
        t = self.b.get(self.tid)
        self.assertEqual(t["status"], "review")
        self.assertIn("abc123", t["notes"][-1]["text"])
        self.assertIn("tests: 5 passed", t["notes"][-1]["text"])

    def test_red_parked_merge_requeues_for_a_fresh_chat(self):
        self.park()
        for code in (merge.RED, merge.CONFLICT, merge.CANNOT, merge.TIMEOUT):
            merge.finish_parked(self.root, self.tid, merge.Result(code, "gate failed (1):\nFAILED x"))
            t = self.b.get(self.tid)
            self.assertEqual((t["status"], t["owner"]), ("triaged", ""), code)
            self.assertIn(merge.CODE_NAMES[code], t["notes"][-1]["text"])
            self.assertIn("fresh chat", t["notes"][-1]["text"])
            self.park()

    def test_frozen_parked_merge_blocks_for_the_lead(self):
        self.park()
        merge.finish_parked(self.root, self.tid, merge.Result(merge.FROZEN, "merges are frozen: release"))
        self.assertEqual(self.b.get(self.tid)["status"], "blocked")

    def test_a_ticket_moved_on_meanwhile_keeps_its_status(self):
        self.park()
        self.b.requeue(self.tid, "by hand")
        merge.finish_parked(self.root, self.tid, merge.Result(merge.RED, "gate failed"))
        t = self.b.get(self.tid)
        self.assertEqual(t["status"], "triaged")
        self.assertIn("RED", t["notes"][-1]["text"])

    def cli(self, **kw):
        a = SimpleNamespace(accept_main=False, train=None, sync_remote=False, ticket=self.tid, no_pre_gate=False,
                            priority=0, wait_max=None, park=False, parked_run=False, note="")
        a.__dict__.update(kw)
        cwd = os.getcwd()
        os.chdir(self.root)
        try:
            return merge._cmd_merge(a)
        finally:
            os.chdir(cwd)

    def test_cli_park_end_to_end(self):
        """The chat's `ak merge --park` exits 7 with the ticket parked; the detached run lands it and sets review."""
        self.busy_gate()
        spawn = mock.Mock(return_value=SimpleNamespace(pid=1))
        real = merge.park_merge
        with mock.patch.object(merge, "park_merge", lambda *a, **k: real(*a, **k, spawn=spawn)):
            self.assertEqual(self.cli(park=True, note="tests ok"), merge.PARKED)
        spawn.assert_called_once()
        self.assertEqual(self.b.get(self.tid)["status"], "parked")
        for f in (state_dir(self.root) / "slots" / "gate").glob("slot-*.json"):
            f.unlink()
        self.assertEqual(self.cli(parked_run=True, no_pre_gate=True, note="tests ok"), merge.OK)
        t = self.b.get(self.tid)
        self.assertEqual(t["status"], "review")
        self.assertEqual(sh("git rev-parse main", self.root), sh("git rev-parse HEAD", self.w))

    def test_cli_parked_run_red_requeues(self):
        self.park()
        self.r.commit_on(self.w, "BROKEN", "x\n")
        self.assertEqual(self.cli(parked_run=True, no_pre_gate=True), merge.RED)
        self.assertEqual(self.b.get(self.tid)["status"], "triaged")


if __name__ == "__main__":
    unittest.main()
