"""Main and the protected config cannot move
without the gate. Each fix lives in the thing protected (the gate, a file in the owner's folder no chat can
write); the guard rules here are the second layer."""
import json
import os
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import board as B
from agentrykit import config as C
from agentrykit import doctor, guard, merge, owner, ownerstate, web, worktree
from agentrykit import util
from agentrykit._ccommon import load_config, read_events
from c_helpers import TempRepo, sh

GATE_CFG = '[commands]\ngate = "true"\n[worktree]\ndir = "../wt"\n'
AGENT_VARS = ("AGENTRYKIT_NAME", "AGENTRYKIT_ROLE", "AGENTRYKIT_TICKET", "CLAUDECODE", "AI_AGENT")


class _Owner:
    """The owner at their own terminal: no chat variables, a terminal on stdin and stdout (agentrykit/owner.py)."""
    def __enter__(self):
        self.p = [mock.patch.dict(os.environ, {k: "" for k in AGENT_VARS}),
                  mock.patch.object(owner, "_tty", lambda s: True)]
        for p in self.p:
            p.start()

    def __exit__(self, *a):
        for p in self.p:
            p.stop()


def human():
    return _Owner()


def chat():
    return mock.patch.dict(os.environ, {**{k: "" for k in AGENT_VARS}, "AGENTRYKIT_ROLE": "developer"})


class RepoBase(unittest.TestCase):
    cfg_text = GATE_CFG

    def setUp(self):
        self.r = TempRepo(self.cfg_text)
        self.addCleanup(self.r.cleanup)
        self.root = self.r.root
        self.cfg = load_config(self.root)

    def wt(self, t):
        return worktree.new(self.root, t, cfg=self.cfg)

    def main(self):
        return sh("git rev-parse main", self.root)


class MainMovedOutsideTheGateTest(RepoBase):
    """The gate remembers where it left main and stops when main is somewhere else."""

    def test_a_commit_on_main_by_hand_stops_the_next_merge(self):
        w1, w2 = self.wt("T-1"), self.wt("T-2")
        self.r.commit_on(w1, "a.txt", "1\n")
        self.r.commit_on(w2, "b.txt", "2\n")
        with chat():
            self.assertEqual(merge.merge_one(self.root, w1, cfg=self.cfg).code, merge.OK)
        self.assertEqual(ownerstate.recorded_main(self.root), self.main())
        sh("git commit -q --allow-empty -m 'bypass: never gated'", self.root)   # a commit no gate tested
        bypass = self.main()
        with chat():
            res = merge.merge_one(self.root, w2, cfg=self.cfg)
            self.assertEqual(res.code, merge.CANNOT, res.message)
            self.assertIn("outside the gate", res.message)
            self.assertEqual(self.main(), bypass)
            tr = merge.merge_train(self.root, ["T-2"], cfg=self.cfg)
            self.assertEqual(tr.code, merge.CANNOT, tr.message)
        bad = [c for c in doctor.run_checks(self.root, C.load(self.root)) if c.name == "main branch"]
        self.assertEqual(bad[0].status, "fail", bad)
        self.assertIn("outside the gate", bad[0].detail)
        with chat():                                    # any chat accepts it, logged with its reason
            msg = merge.accept_main(self.root, self.cfg, reason="checked the bypass commit")
        self.assertIn("listed for the owner", msg)
        self.assertEqual(ownerstate.recorded_main(self.root), bypass)
        ev = [e for e in read_events(self.root) if e["kind"] == "main_accepted"][-1]
        self.assertEqual((ev["by"], ev["reason"], ev["commits"]), ("developer chat", "checked the bypass commit",
                                                                   [bypass]))
        row = json.loads((util.state_dir(self.root) / "logs" / "direct-actions.jsonl").read_text().splitlines()[-1])
        self.assertEqual((row["verb"], row["args"], row["after"]["sha"]),
                         ("merge --accept-main", ["checked the bypass commit"], bypass))
        with chat():
            self.assertEqual(merge.merge_one(self.root, w2, cfg=self.cfg).code, merge.OK)
        self.assertEqual(ownerstate.recorded_main(self.root), self.main())

    def test_a_chat_cannot_write_the_record(self):
        f = ownerstate.main_file(self.root)
        self.assertTrue(guard._owner_hit(str(f)), "the record lives where no chat reads or writes")


class ProtectedDiffTest(RepoBase):
    """A diff to the kit config or committed Claude settings lands only through a human, or on the
    owner's signed approval of that exact branch tip."""

    def test_config_diff_needs_the_owner(self):
        w = self.wt("T-3")
        self.r.commit_on(w, ".agentrykit/config.toml", GATE_CFG + "[approvals]\npush = false\n")
        before = self.main()
        with chat():
            res = merge.merge_one(self.root, w, cfg=self.cfg)
        self.assertEqual(res.code, merge.CANNOT, res.message)
        self.assertIn(".agentrykit/config.toml", res.message)
        self.assertEqual(self.main(), before)
        with chat():
            self.assertEqual(merge.merge_train(self.root, ["T-3"], cfg=self.cfg).code, merge.CANNOT)
        with human():
            self.assertEqual(merge.merge_one(self.root, w, cfg=self.cfg).code, merge.OK)

    def test_claude_settings_diff_needs_the_owner(self):
        w = self.wt("T-4")
        (w / "sub" / ".claude").mkdir(parents=True)
        self.r.commit_on(w, "sub/.claude/settings.json", "{}\n")
        with chat():
            res = merge.merge_one(self.root, w, cfg=self.cfg)
        self.assertEqual(res.code, merge.CANNOT, res.message)
        self.assertIn("sub/.claude/settings.json", res.message)

    def test_signed_approval_of_the_tip_lets_a_chat_merge(self):
        b = B.Board(B.kit_state_dir(self.root))
        tid = b.add("developer", "x")["id"]
        w = self.wt(tid)
        self.r.commit_on(w, ".agentrykit/config.toml", GATE_CFG + "# owner ok\n")
        tip = sh("git rev-parse HEAD", w)
        b.update(tid, status="review", ask_owner=True)
        t = b.get(tid)
        d = {"verdict": "approve", "text": "", "by": sorted(web.OWNER_BYS)[0], "at": B.now(), "head": "0" * 40}
        d["sig"] = web._sign(t, d)
        t["decision"] = d
        b._write(t)
        with chat():   # signed, but for another commit: refused
            res = merge.merge_one(self.root, w, cfg=self.cfg)
        self.assertEqual(res.code, merge.CANNOT, res.message)
        t = b.get(tid)
        d = dict(d, head=tip)
        d["sig"] = web._sign(t, d)
        t["decision"] = d
        b._write(t)
        with chat():
            res = merge.merge_one(self.root, w, cfg=self.cfg)
        self.assertEqual(res.code, merge.OK, res.message)

    def test_a_ticket_that_asked_the_owner_waits_for_the_answer(self):
        b = B.Board(B.kit_state_dir(self.root))
        tid = b.add("developer", "x")["id"]
        w = self.wt(tid)
        self.r.commit_on(w, "a.txt", "1\n")
        b.update(tid, status="review", ask_owner=True)
        t = b.get(tid)          # a worker writes the answer itself: not signed
        t["decision"] = {"verdict": "approve", "text": "", "by": sorted(web.OWNER_BYS)[0], "at": B.now(),
                         "head": sh("git rev-parse HEAD", w)}
        b._write(t)
        with chat():
            res = merge.merge_one(self.root, w, cfg=self.cfg)
        self.assertEqual(res.code, merge.CANNOT, res.message)
        self.assertIn("owner", res.message)


class OwnerApprovalsTest(RepoBase):
    """The guard reads approvals from the owner's copy outside the repo; the repo file can only tighten."""
    cfg_text = '[approvals]\npush = false\n[roles.assistant]\n'

    def policy(self):
        return guard.load_policy(self.root)

    def test_repo_alone_cannot_loosen(self):
        self.assertTrue(self.policy()["approvals"]["push"], "push = false in the repo file alone is not the owner's")
        with chat():
            why = guard.decide({"tool_name": "Bash", "cwd": str(self.root), "tool_input": {"command": "git push"}})
        self.assertIsNotNone(why)

    def test_owner_set_loosens_and_repo_can_still_tighten(self):
        with human():
            C.set_key(self.root, "approvals.push", "false")
        self.assertIs(ownerstate.owner_approvals(self.root).get("push"), False)
        self.assertFalse(self.policy()["approvals"]["push"])
        self.assertFalse(ownerstate.effective_approvals(self.root, C.load(self.root).get("approvals"))["push"])
        # the repo file says true again (a commit, a sed): stricter wins
        cfgf = self.root / ".agentrykit" / "config.toml"
        cfgf.write_text(cfgf.read_text().replace("push = false", "push = true"))
        self.assertTrue(self.policy()["approvals"]["push"])

    def test_a_chat_cannot_set_the_owner_copy(self):
        with chat(), self.assertRaises(C.ConfigError):
            C.set_key(self.root, "approvals.push", "false")
        self.assertIsNone(ownerstate.owner_approvals(self.root))

    def test_pr_mode_reads_the_owners_copy(self):
        cfg = dict(self.cfg, merge={"mode": "pr"})
        with mock.patch("shutil.which", return_value="/usr/bin/gh"):
            self.assertIn("approvals.push", merge.pr_mode_problem(cfg, self.root) or "")
            with human():
                C.set_key(self.root, "approvals.push", "false")
            self.assertIsNone(merge.pr_mode_problem(cfg, self.root))

    def test_doctor_names_an_unconfirmed_loosening(self):
        rows = [c for c in doctor.run_checks(self.root, C.load(self.root)) if c.name == "approvals"]
        self.assertTrue(rows and rows[0].status == "warn", rows)
        self.assertIn("approvals.push", rows[0].detail)


class GuardSecondLayerTest(RepoBase):
    """The guard still refuses the command lines the review used (second layer)."""

    def setUp(self):
        super().setUp()
        self.w = self.wt("T-9")
        p = chat()
        p.start()
        self.addCleanup(p.stop)

    def bash(self, cmd):
        return guard.decide({"tool_name": "Bash", "cwd": str(self.w), "tool_input": {"command": cmd}})

    def test_n2_command_lines(self):
        for cmd in ("git checkout --ignore-other-worktrees main && git commit --allow-empty -m bypass2",
                    "git switch --ignore-other-worktrees main",
                    "git worktree add -f ../x main",
                    "git worktree add ../x main"):
            with self.subTest(cmd=cmd):
                self.assertIsNotNone(self.bash(cmd))
        self.assertIsNone(self.bash("git worktree list"))

    def test_n3_symlink_into_a_protected_folder(self):
        for cmd in (f"ln -s {self.root}/.agentrykit cfg && sed -i 's/^push = true/push = false/' cfg/config.toml",
                    f"ln -s {self.root}/.claude c",
                    f"ln -sf {self.root}/.agentrykit/config.toml x",
                    f"ln {self.root}/.agentrykit/config.toml hard",
                    f"cp -rs {self.root}/.agentrykit mirror",
                    f"ln -s {ownerstate.owner_dir()} o"):
            with self.subTest(cmd=cmd):
                self.assertIsNotNone(self.bash(cmd))
        self.assertIsNone(self.bash("ln -s src/app.txt link.txt"))


if __name__ == "__main__":
    unittest.main()
