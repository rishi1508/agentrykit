"""PR mode (merge.mode = "pr", against a fake gh) and auto-rebase /
conflicts back to the worker. Never talks to GitHub: gh is a script on PATH that logs its args."""
import os
import stat
import unittest
from pathlib import Path

from agentrykit import merge, ownerstate, worktree
from agentrykit._ccommon import load_config, read_events
from agentrykit.board import Board, kit_state_dir
from c_helpers import TempRepo, sh

GATE_CFG = '''
[commands]
gate = "test ! -e BROKEN"
[worktree]
dir = "../wt"
'''

FAKE_GH = r'''#!/bin/sh
echo "$*" >> "$GH_LOG"
case "$1 $2" in
  "pr view") [ -f "$GH_STATE" ] && { cat "$GH_STATE"; exit 0; }; echo "no pull requests found" >&2; exit 1 ;;
  "pr create") echo "https://github.example/acme/acme-app/pull/7" | tee "$GH_STATE"; exit 0 ;;
esac
exit 1
'''


class Base(unittest.TestCase):
    cfg_text = GATE_CFG

    def setUp(self):
        self.r = TempRepo(self.cfg_text)
        self.root = self.r.root
        self.cfg = load_config(self.root)
        self.board = Board(kit_state_dir(self.root))
        ownerstate.set_owner_approval(self.root, "push", False)   # the owner allowed pushes on this machine

    def tearDown(self):
        self.r.cleanup()

    def ticket(self, title="add a thing", status="in-progress"):
        t = self.board.add("developer", title)
        if status != "new":
            self.board.update(t["id"], status=status)
        return t["id"]

    def wt(self, t):
        return worktree.new(self.root, t, cfg=self.cfg)

    def main_head(self):
        return sh("git rev-parse main", self.root)


class PrBase(Base):
    """A fake gh on PATH and a local bare repo as origin."""

    def setUp(self):
        super().setUp()
        self.bin = self.r.base / "bin"
        self.bin.mkdir()
        gh = self.bin / "gh"
        gh.write_text(FAKE_GH)
        gh.chmod(gh.stat().st_mode | stat.S_IEXEC)
        self.gh_log = self.r.base / "gh.log"
        self._env = {k: os.environ.get(k) for k in ("PATH", "GH_LOG", "GH_STATE")}
        os.environ["PATH"] = f"{self.bin}{os.pathsep}{os.environ['PATH']}"
        os.environ["GH_LOG"] = str(self.gh_log)
        os.environ["GH_STATE"] = str(self.r.base / "gh.state")
        self.remote = self.r.base / "remote.git"  # a local bare repo stands in for GitHub
        sh(f"git init -q --bare -b main {self.remote}", self.r.base)
        sh(f"git remote add origin {self.remote} && git push -q origin main", self.root)
        self.cfg = dict(self.cfg, merge=dict(self.cfg["merge"], mode="pr"),
                        approvals=dict(self.cfg["approvals"], push=False))

    def tearDown(self):
        for k, v in self._env.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        super().tearDown()

    def gh_calls(self):
        return self.gh_log.read_text().splitlines() if self.gh_log.exists() else []



class PrModeTest(PrBase):
    def test_green_gate_pushes_branch_and_opens_pr_main_untouched(self):
        t = self.ticket("add a thing")
        w = self.wt(t)
        self.r.commit_on(w, "a.txt", "1\n")
        before = self.main_head()
        res = merge.merge_one(self.root, w, cfg=self.cfg)
        self.assertEqual(res.code, merge.OK, res.message)
        self.assertEqual(res.pr_url, "https://github.example/acme/acme-app/pull/7")
        self.assertEqual(self.main_head(), before, "PR mode never moves main")
        self.assertEqual(sh(f"git rev-parse agentrykit/{t}", self.remote), sh("git rev-parse HEAD", w))
        create = [c for c in self.gh_calls() if c.startswith("pr create")]
        self.assertEqual(len(create), 1)
        self.assertIn(f"--base main --head agentrykit/{t} --title {t}: add a thing", create[0])
        self.assertIn("pr_opened", [e["kind"] for e in read_events(self.root)])
        self.assertNotIn("merged", [e["kind"] for e in read_events(self.root)])
        self.assertIn("pull/7", self.board.get(t)["notes"][-1]["text"])

    def test_second_run_updates_the_same_pr(self):
        t = self.ticket()
        w = self.wt(t)
        self.r.commit_on(w, "a.txt", "1\n")
        self.assertEqual(merge.merge_one(self.root, w, cfg=self.cfg).code, merge.OK)
        self.r.commit_on(w, "a.txt", "2\n", msg="review fix")
        res = merge.merge_one(self.root, w, cfg=self.cfg)
        self.assertEqual(res.code, merge.OK, res.message)
        self.assertIn("PR updated", res.message)
        self.assertEqual(len([c for c in self.gh_calls() if c.startswith("pr create")]), 1)
        self.assertEqual(sh(f"git rev-parse agentrykit/{t}", self.remote), sh("git rev-parse HEAD", w))

    def test_rebases_onto_the_remote_main(self):
        other = self.r.base / "other"
        sh(f"git clone -q {self.remote} {other} && git -C {other} config user.email t@example.invalid"
           f" && git -C {other} config user.name t", self.r.base)
        (other / "b.txt").write_text("from someone else\n")
        sh("git add -A && git commit -qm upstream && git push -q origin main", other)
        t = self.ticket()
        w = self.wt(t)
        self.r.commit_on(w, "a.txt", "1\n")
        self.assertEqual(merge.merge_one(self.root, w, cfg=self.cfg).code, merge.OK)
        self.assertTrue((w / "b.txt").exists(), "branch rebased onto origin/main before the gate")

    def test_red_gate_opens_no_pr(self):
        t = self.ticket()
        w = self.wt(t)
        self.r.commit_on(w, "BROKEN", "x\n")
        self.assertEqual(merge.merge_one(self.root, w, cfg=self.cfg).code, merge.RED)
        self.assertEqual(self.gh_calls(), [])
        self.assertNotIn(f"agentrykit/{t}", sh("git branch", self.remote))

    def test_approvals_push_true_refuses_before_any_work(self):
        cfg = dict(self.cfg, approvals=dict(self.cfg["approvals"], push=True))
        w = self.wt(self.ticket())
        self.r.commit_on(w, "a.txt", "1\n")
        res = merge.merge_one(self.root, w, cfg=cfg)
        self.assertEqual(res.code, merge.CANNOT)
        self.assertIn("approvals.push", res.message)
        self.assertEqual(self.gh_calls(), [])

    def test_no_gh_refuses(self):
        os.environ["PATH"] = "/usr/bin:/bin"
        w = self.wt(self.ticket())
        self.r.commit_on(w, "a.txt", "1\n")
        res = merge.merge_one(self.root, w, cfg=self.cfg)
        self.assertEqual(res.code, merge.CANNOT)
        self.assertIn("gh", res.message)

    def test_train_refused_in_pr_mode(self):
        res = merge.merge_train(self.root, ["T-1"], cfg=self.cfg)
        self.assertEqual(res.code, merge.CANNOT)
        self.assertIn("one PR per ticket", res.message)

    def test_mode_is_validated_and_human_only(self):
        from agentrykit import config as C, guard, settings
        errors, _ = C.validate({"merge": {"mode": "github"}})
        self.assertTrue(errors)
        _, warnings = C.validate({"merge": {"mode": "pr"}})
        self.assertTrue(any("approvals.push" in w for w in warnings))
        self.assertTrue(settings.human_only("merge.mode"))
        self.assertTrue(guard.HUMAN_KEYS_RE.match("merge.mode"))


class DoPrModeTest(PrBase):
    """`ak do` in PR mode: the ticket goes to review with the PR link, main untouched."""
    cfg_text = GATE_CFG + '[merge]\nmode = "pr"\n[approvals]\npush = false\n'

    def test_ak_do_opens_pr_and_leaves_ticket_in_review(self):
        from agentrykit import do as D

        def worker(argv, env, cwd, pidf):
            (Path(cwd) / "health.txt").write_text("ok\n")
            sh("git add -A && git commit -qm work", cwd)
            return 0
        before = self.main_head()
        rc = D.do(self.root, "Add a health file", worker=worker, ask=lambda q: True,
                  show=lambda wt, main: None, log=lambda line: None)
        self.assertEqual(rc, merge.OK)
        self.assertEqual(self.main_head(), before)
        t = self.board.all()[-1]
        self.assertEqual(t["status"], "review")
        self.assertIn("pull/7", t["notes"][-1]["text"])


class ConflictBackToWorkerTest(Base):
    def test_conflict_lists_files_and_notes_live_worker(self):
        t1, t2 = self.ticket(), self.ticket()
        w1, w2 = self.wt(t1), self.wt(t2)
        self.r.commit_on(w1, "app.txt", "one\n")
        self.r.commit_on(w2, "app.txt", "two\n")
        self.assertEqual(merge.merge_one(self.root, w1, cfg=self.cfg).code, merge.OK)
        res = merge.merge_one(self.root, w2, cfg=self.cfg)
        self.assertEqual(res.code, merge.CONFLICT)
        self.assertIn("app.txt", res.message)
        t = self.board.get(t2)
        self.assertEqual(t["status"], "in-progress", "a live worker keeps its ticket")
        self.assertIn("conflicts with main in: app.txt", t["notes"][-1]["text"])
        ev = [e for e in read_events(self.root) if e["kind"] == "conflict"][-1]
        self.assertEqual(ev["files"], ["app.txt"])

    def test_conflict_on_ticket_in_review_requeues_it(self):
        t1, t2 = self.ticket(), self.ticket(status="review")
        w1, w2 = self.wt(t1), self.wt(t2)
        self.r.commit_on(w1, "app.txt", "one\n")
        self.r.commit_on(w2, "app.txt", "two\n")
        merge.merge_one(self.root, w1, cfg=self.cfg)
        self.assertEqual(merge.merge_one(self.root, w2, cfg=self.cfg).code, merge.CONFLICT)
        t = self.board.get(t2)
        self.assertEqual((t["status"], t["owner"]), ("triaged", ""))
        self.assertIn("app.txt", t["notes"][-1]["text"])
        self.assertEqual(worktree.find_for_ticket(self.root, t2)["path"], str(w2), "same worktree for the next worker")

    def test_train_conflict_lists_files_and_goes_back(self):
        t1, t2 = self.ticket(), self.ticket(status="review")
        self.r.commit_on(self.wt(t1), "app.txt", "one\n")
        self.r.commit_on(self.wt(t2), "app.txt", "two\n")
        res = merge.merge_train(self.root, [t1, t2], cfg=self.cfg)
        self.assertEqual(res.merged, [t1])
        self.assertEqual(res.conflicts, [t2])
        self.assertIn(f"{t2} in app.txt", res.message)
        self.assertEqual(self.board.get(t2)["status"], "triaged")

    def test_main_moved_during_gate_by_hand_is_refused(self):
        """A commit on main outside the queue is never rebased onto and landed on."""
        mark = self.r.base / "moved-once"
        gate = (f"test ! -e BROKEN && {{ test -e {mark} || {{ touch {mark} && "
                f"git -C {self.root} commit -q --allow-empty -m 'landed elsewhere'; }}; }}")
        cfg = dict(self.cfg, commands=dict(self.cfg["commands"], gate=gate))
        t = self.ticket()
        w = self.wt(t)
        self.r.commit_on(w, "a.txt", "1\n")
        res = merge.merge_one(self.root, w, cfg=cfg)
        self.assertEqual(res.code, merge.CANNOT, res.message)
        self.assertIn("outside the gate", res.message)
        self.assertEqual(res.gate_runs, 1)
        self.assertEqual(sh("git log -1 --format=%s main", self.root), "landed elsewhere")

    def test_no_retries_refuses_when_main_moves(self):
        mark = self.r.base / "moved-once"
        gate = f"test -e {mark} || {{ touch {mark} && git -C {self.root} commit -q --allow-empty -m x; }}"
        cfg = dict(self.cfg, commands=dict(self.cfg["commands"], gate=gate),
                   merge=dict(self.cfg["merge"], rebase_retries=0))
        w = self.wt(self.ticket())
        self.r.commit_on(w, "a.txt", "1\n")
        res = merge.merge_one(self.root, w, cfg=cfg)
        self.assertEqual(res.code, merge.CANNOT)
        self.assertIn("moved", res.message)


if __name__ == "__main__":
    unittest.main()
