"""A queued ak merge that dies (its chat retired, a kill, a crash) leaves a board note and re-queues itself."""
import json
import os
import subprocess
import unittest
from unittest import mock

from agentrykit import merge, worktree
from agentrykit import board as B
from agentrykit._ccommon import load_config, read_events, state_dir
from c_helpers import TempRepo, sh

CFG = '''
[commands]
gate = "true"
[worktree]
dir = "../wt"
'''


def dead_pid() -> int:
    p = subprocess.Popen(["true"])
    p.wait()
    return p.pid


class MergeDiedTest(unittest.TestCase):
    def setUp(self):
        self.r = TempRepo(CFG)
        self.root = self.r.root
        self.cfg = load_config(self.root)
        self.tid = B.board_for(self.root).add("developer", "a ticket")["id"]
        self.w = worktree.new(self.root, self.tid, cfg=self.cfg)
        self.r.commit_on(self.w, "a.txt", "hello\n")
        self.spawned = []

    def tearDown(self):
        self.r.cleanup()

    def rec_path(self):
        return state_dir(self.root) / "merges" / f"{self.tid}.json"

    def write_rec(self, **over):
        rec = {"pid": dead_pid(), "start": "1", "ticket": self.tid, "role": "developer", "requeues": 0,
               "since": "2026-12-11T09:45:53"}
        rec.update(over)
        self.rec_path().parent.mkdir(parents=True, exist_ok=True)
        self.rec_path().write_text(json.dumps(rec))
        return rec

    def reap(self):
        return merge.reap_dead_merges(self.root, self.cfg, spawn=lambda *a, **k: self.spawned.append((a, k)) or 4242)

    def notes(self):
        return [n.get("text", "") for n in B.board_for(self.root).get(self.tid).get("notes", [])]

    # ---- the record a running merge leaves

    def test_record_while_running_gone_after(self):
        seen = {}

        def fake(root, wt, **kw):
            seen.update(json.loads(self.rec_path().read_text()))
            return merge.Result(merge.RED, "red")
        with mock.patch.object(merge, "_merge_one", fake):
            merge.merge_one(self.root, self.w, cfg=self.cfg)
        self.assertEqual(seen["pid"], os.getpid())
        self.assertEqual(seen["ticket"], self.tid)
        self.assertFalse(self.rec_path().exists())

    def test_record_gone_after_exception(self):
        def boom(root, wt, **kw):
            raise KeyboardInterrupt
        with mock.patch.object(merge, "_merge_one", boom), self.assertRaises(KeyboardInterrupt):
            merge.merge_one(self.root, self.w, cfg=self.cfg)
        self.assertFalse(self.rec_path().exists())

    def test_green_merge_leaves_no_record(self):
        res = merge.merge_one(self.root, self.w, cfg=self.cfg)
        self.assertEqual(res.code, merge.OK, res.message)
        self.assertFalse(self.rec_path().exists())

    # ---- the reaper

    def test_dead_merge_noted_and_requeued_once(self):
        rec = self.write_rec()
        self.assertEqual(self.reap(), [self.tid])
        self.assertEqual(len(self.spawned), 1)
        (ticket, env), _ = self.spawned[0]
        self.assertEqual(ticket, self.tid)
        self.assertEqual(env["AGENTRYKIT_ROLE"], "developer")
        self.assertEqual(env["AK_MERGE_REQUEUES"], "1")
        self.assertFalse(self.rec_path().exists())
        ev = [e for e in read_events(self.root) if e.get("kind") == "merge_died"]
        self.assertEqual(ev[-1]["ticket"], self.tid)
        self.assertEqual(ev[-1]["pid"], rec["pid"])
        self.assertTrue(any(f"pid {rec['pid']}" in n and "re-queued" in n for n in self.notes()), self.notes())
        self.assertEqual(self.reap(), [])
        self.assertEqual(len(self.spawned), 1)

    def test_live_merge_untouched(self):
        start = merge._proc_start(os.getpid())
        self.write_rec(pid=os.getpid(), start=start)
        self.assertEqual(self.reap(), [])
        self.assertTrue(self.rec_path().exists())
        self.assertEqual(self.spawned, [])

    def test_reused_pid_counts_as_dead(self):
        self.write_rec(pid=os.getpid(), start="not-my-start")
        self.assertEqual(self.reap(), [self.tid])
        self.assertEqual(len(self.spawned), 1)

    def test_already_landed_not_requeued(self):
        sh(f"git merge --ff-only {merge.BRANCH_PREFIX}{self.tid}", self.root)
        self.write_rec()
        self.assertEqual(self.reap(), [])
        self.assertEqual(self.spawned, [])
        self.assertFalse(self.rec_path().exists())

    def test_cap_on_requeues(self):
        self.write_rec(requeues=merge.MAX_REQUEUES)
        self.assertEqual(self.reap(), [self.tid])
        self.assertEqual(self.spawned, [])
        self.assertTrue(any("not re-queued" in n for n in self.notes()), self.notes())

    def test_person_merge_requeued_without_role(self):
        self.write_rec(role=None)
        self.reap()
        (_, env), _ = self.spawned[0]
        self.assertNotIn("AGENTRYKIT_ROLE", env)


if __name__ == "__main__":
    unittest.main()
