import os
import unittest
from pathlib import Path

from agentrykit import merge, worktree
from agentrykit._ccommon import load_config, read_events
from c_helpers import TempRepo, sh

GATE_CFG = '''
[commands]
gate = "test ! -e BROKEN"
pre_gate = "! grep -l SYNTAX {files}"
[worktree]
dir = "../wt"
'''


class LandTrainTest(unittest.TestCase):
    """The bisect control flow, with a fake gate."""

    def run_train(self, branches, bad=(), conflicts=()):
        landed = []
        pending = {}

        def try_set(bs):
            conf = [b for b in bs if b in conflicts]
            ok = [b for b in bs if b not in conf]
            pending["ok"] = ok
            return ("red" if any(b in bad for b in ok) else "green"), conf

        def commit():
            landed.extend(pending["ok"])

        merged, failed, conf, runs = merge.land_train(branches, try_set=try_set, commit=commit)
        self.assertEqual(landed, merged)
        return merged, failed, conf, runs

    def test_all_green_one_run(self):
        self.assertEqual(self.run_train(list("abcd")), (list("abcd"), [], [], 1))

    def test_one_culprit_isolated(self):
        merged, failed, _, runs = self.run_train(list("abcdefgh"), bad={"f"})
        self.assertEqual(failed, ["f"])
        self.assertEqual(sorted(merged), sorted("abcdegh"))
        self.assertLessEqual(runs, 7)

    def test_two_culprits_and_a_conflict(self):
        merged, failed, conf, _ = self.run_train(list("abcde"), bad={"a", "e"}, conflicts={"c"})
        self.assertEqual(sorted(failed), ["a", "e"])
        self.assertEqual(conf, ["c"])
        self.assertEqual(sorted(merged), ["b", "d"])

    def test_no_bisect_fails_all(self):
        merged, failed, _, runs = merge.land_train(
            ["a", "b"], try_set=lambda bs: ("red", []), commit=lambda: None, bisect=False)
        self.assertEqual((merged, failed, runs), ([], ["a", "b"], 1))


class LandTrainPinTest(unittest.TestCase):
    """A red full run whose failed tests are pinned on one ticket lands the rest without bisecting."""

    def test_pinned_suspect_fails_and_the_rest_lands_in_one_commit(self):
        landed, seen = [], []

        def try_set(bs):
            seen.append(list(bs))
            return ("red" if "c" in bs else "green"), []

        def pin(bs):
            self.assertEqual(bs, list("abcde"))
            landed.append("rest")
            return "c", 3

        merged, failed, _, runs = merge.land_train(list("abcde"), try_set=try_set, commit=lambda: landed.append(1),
                                                   pin=pin)
        self.assertEqual((merged, failed, runs), (list("abde"), ["c"], 4))
        self.assertEqual(seen, [list("abcde")])           # the full run only: no bisect half was gated
        self.assertEqual(landed, ["rest", 1])

    def test_not_pinned_bisects_as_before(self):
        calls = []
        merged, failed, _, runs = merge.land_train(
            list("abcd"), try_set=lambda bs: (("red" if "d" in bs else "green"), []), commit=lambda: None,
            pin=lambda bs: calls.append(bs) or (None, 2))
        self.assertEqual((sorted(merged), failed), (list("abc"), ["d"]))
        self.assertEqual(calls, [list("abcd")])           # tried once, on the full run only, never on a half
        self.assertGreater(runs, 3)


class MergeRepoTest(unittest.TestCase):
    def setUp(self):
        self.r = TempRepo(GATE_CFG)
        self.root = self.r.root
        self.cfg = load_config(self.root)

    def tearDown(self):
        self.r.cleanup()

    def wt(self, t):
        return worktree.new(self.root, t, cfg=self.cfg)

    def main_head(self):
        return sh("git rev-parse main", self.root)

    def test_merge_green_fast_forwards_main_and_checkout(self):
        w = self.wt("T-1")
        self.r.commit_on(w, "a.txt", "hello\n")
        res = merge.merge_one(self.root, w, cfg=self.cfg)
        self.assertEqual(res.code, merge.OK, res.message)
        self.assertEqual(self.main_head(), sh("git rev-parse HEAD", w))
        self.assertTrue((self.root / "a.txt").exists(), "main checkout follows")
        kinds = [e["kind"] for e in read_events(self.root)]
        self.assertIn("merged", kinds)

    def test_rebases_onto_moved_main(self):
        w1, w2 = self.wt("T-1"), self.wt("T-2")
        self.r.commit_on(w1, "a.txt", "1\n")
        self.r.commit_on(w2, "b.txt", "2\n")
        self.assertEqual(merge.merge_one(self.root, w1, cfg=self.cfg).code, merge.OK)
        res = merge.merge_one(self.root, w2, cfg=self.cfg)
        self.assertEqual(res.code, merge.OK, res.message)
        self.assertTrue((self.root / "a.txt").exists() and (self.root / "b.txt").exists())

    def test_gate_red_leaves_main(self):
        w = self.wt("T-3")
        before = self.main_head()
        self.r.commit_on(w, "BROKEN", "x\n")
        res = merge.merge_one(self.root, w, cfg=self.cfg)
        self.assertEqual(res.code, merge.RED)
        self.assertEqual(self.main_head(), before)

    def test_pre_gate_red_runs_no_gate(self):
        w = self.wt("T-4")
        self.r.commit_on(w, "c.txt", "SYNTAX\n")
        res = merge.merge_one(self.root, w, cfg=self.cfg)
        self.assertEqual(res.code, merge.RED)
        self.assertIn("pre-gate", res.message)
        self.assertEqual(res.gate_runs, 0)

    def test_conflict_exit_2_and_branch_restored(self):
        w1, w2 = self.wt("T-5"), self.wt("T-6")
        self.r.commit_on(w1, "app.txt", "one\n")
        self.r.commit_on(w2, "app.txt", "two\n")
        self.assertEqual(merge.merge_one(self.root, w1, cfg=self.cfg).code, merge.OK)
        res = merge.merge_one(self.root, w2, cfg=self.cfg)
        self.assertEqual(res.code, merge.CONFLICT)
        self.assertEqual((w2 / "app.txt").read_text(), "two\n")
        self.assertFalse((Path(sh("git rev-parse --git-dir", w2)) / "rebase-merge").exists())

    def diverged_origin(self):
        """Origin's main has commits local main lacks, and local main has its own; both touch app.txt."""
        sh("git clone -q --bare . ../origin.git && git remote add origin ../origin.git", self.root)
        other = self.r.base / "other"
        sh(f"git clone -q {self.r.base / 'origin.git'} {other}", self.r.base)
        sh("git config user.email t@example.invalid && git config user.name t", other)
        for i in range(3):  # several upstream commits on the same lines: a linear replay clashes
            self.r.commit_on(other, "app.txt", f"v1\norigin {i}\n", msg=f"origin {i}")
        sh("git push -q origin main", other)
        self.r.commit_on(self.root, "app.txt", "v1\nlocal\n", msg="local main")
        sh("git fetch -q origin", self.root)

    def test_branch_that_merged_diverged_origin_lands_without_conflict(self):
        """The branch merged origin/main and local main cleanly; main is its ancestor, so it fast-forwards."""
        self.diverged_origin()
        w = self.wt("T-11")
        sh("git merge -q origin/main || true", w)
        (w / "app.txt").write_text("v1\nlocal\norigin 2\n")
        sh("git add -A && git commit -qm 'merge origin/main' --no-edit", w)
        self.r.commit_on(w, "feat.txt", "x\n")
        tip = sh("git rev-parse HEAD", w)
        res = merge.merge_one(self.root, w, cfg=self.cfg)
        self.assertEqual(res.code, merge.OK, res.message)
        self.assertEqual(self.main_head(), tip, "landed as a fast-forward, nothing rewritten")

    def test_branch_with_merges_is_merged_with_a_moved_main_not_rebased(self):
        """Main moved after the branch merged origin; the branch is merged with main, its merges kept."""
        self.diverged_origin()
        w = self.wt("T-12")
        sh("git merge -q origin/main || true", w)
        (w / "app.txt").write_text("v1\nlocal\norigin 2\n")
        sh("git add -A && git commit -qm 'merge origin/main' --no-edit", w)
        merge_sha = sh("git rev-parse HEAD", w)
        self.r.commit_on(self.root, "other.txt", "y\n", msg="main moves on")
        self.assertEqual(merge.sync_how(w, "main"), "git merge main")
        res = merge.merge_one(self.root, w, cfg=self.cfg)
        self.assertEqual(res.code, merge.OK, res.message)
        sh(f"git merge-base --is-ancestor {merge_sha} main", self.root)  # the branch's merge commit is kept
        self.assertTrue((self.root / "other.txt").exists())

    def test_conflict_goes_back_to_the_worker_on_the_ticket(self):
        """A clean rebase lands; a conflict lists the files on the ticket, main stays put, and a
        ticket already in review (worker gone) is requeued; a live worker's ticket keeps its status."""
        from agentrykit.board import Board
        b = Board(self.r.state)
        t_ok, t_rev, t_live = (b.add("developer", f"t{i}")["id"] for i in range(3))
        w_ok, w_rev, w_live = self.wt(t_ok), self.wt(t_rev), self.wt(t_live)
        self.r.commit_on(w_ok, "app.txt", "one\n")
        self.r.commit_on(w_rev, "app.txt", "two\n")
        self.r.commit_on(w_live, "app.txt", "three\n")
        self.r.commit_on(w_live, "other.txt", "o\n")
        self.r.commit_on(self.root, "readme2.txt", "main moved\n")   # the clean branch is behind main
        self.assertEqual(merge.merge_one(self.root, w_ok, cfg=self.cfg).code, merge.OK)
        main1 = self.main_head()
        for tid in (t_rev, t_live):
            b.claim(tid, "dev")
        b.update(t_rev, status="review")
        for tid, w in ((t_rev, w_rev), (t_live, w_live)):
            tip = sh("git rev-parse HEAD", w)
            res = merge.merge_one(self.root, w, cfg=self.cfg)
            self.assertEqual(res.code, merge.CONFLICT, res.message)
            self.assertIn("app.txt", res.message)
            self.assertNotIn("other.txt", res.message)
            self.assertEqual(self.main_head(), main1)
            self.assertEqual(sh("git rev-parse HEAD", w), tip)               # never auto-resolved
            note = b.get(tid)["notes"][-1]["text"]
            self.assertIn("app.txt", note)
            self.assertIn("git rebase main", note)
        self.assertEqual(b.get(t_rev)["status"], "triaged")
        self.assertEqual(b.get(t_rev)["owner"], "")
        self.assertEqual(b.get(t_live)["status"], "in-progress")

    def cli_merge(self, ticket):
        from types import SimpleNamespace
        a = SimpleNamespace(accept_main=False, train=None, sync_remote=False, ticket=ticket, no_pre_gate=False,
                            priority=0, wait_max=None)
        cwd = os.getcwd()
        os.chdir(self.root)
        try:
            return merge._cmd_merge(a)
        finally:
            os.chdir(cwd)

    def test_ticket_whose_worktree_is_gone_is_merged_from_its_branch(self):
        """The worker closed and its worktree went; the branch is there, so ak merge makes the worktree again."""
        from unittest import mock
        w = self.wt("T-12")
        self.r.commit_on(w, "gone.txt", "x\n")
        tip = sh("git rev-parse HEAD", w)
        sh(f"rm -rf {w}", self.root)          # gone without `git worktree remove`: still registered, prunable
        with mock.patch("agentrykit.board._stop_chat"):
            self.assertEqual(self.cli_merge("T-12"), merge.OK)
        self.assertEqual(self.main_head(), tip)
        w = self.wt("T-13")
        self.r.commit_on(w, "gone2.txt", "y\n")
        sh(f"git worktree remove --force {w}", self.root)        # removed properly: not registered at all
        with mock.patch("agentrykit.board._stop_chat"):
            self.assertEqual(self.cli_merge("T-13"), merge.OK)
        self.assertTrue((self.root / "gone2.txt").exists())
        self.assertEqual(self.cli_merge("T-99"), merge.CANNOT)    # no branch either

    def test_merged_by_someone_else_sets_done_and_closes_the_worker_chat(self):
        """The top chat or the owner merges a ticket: it goes to done and its open worker chat is closed;
        the worker's own merge is left to the worker."""
        from unittest import mock
        from agentrykit.board import Board
        b = Board(self.r.state)
        t1, t2 = (b.add("developer", f"t{i}")["id"] for i in range(2))
        for tid in (t1, t2):
            b.claim(tid, "dev")
            self.r.commit_on(self.wt(tid), f"{tid}.txt", "x\n")
        with mock.patch.dict(os.environ, {"AGENTRYKIT_TICKET": "T-other"}), \
                mock.patch("agentrykit.board._stop_chat") as stop:
            self.assertEqual(self.cli_merge(t1), merge.OK)
        self.assertEqual(b.get(t1)["status"], "done")
        stop.assert_called_once()
        self.assertEqual(stop.call_args[0][0], t1)
        with mock.patch.dict(os.environ, {"AGENTRYKIT_TICKET": t2}), \
                mock.patch("agentrykit.board._stop_chat") as stop:
            self.assertEqual(self.cli_merge(t2), merge.OK)
        self.assertEqual(b.get(t2)["status"], "in-progress")
        stop.assert_not_called()

    def test_untracked_file_is_refused_so_the_gate_tests_what_lands(self):
        """TEAM-1: the gate runs in the worktree and would see a file that was never added."""
        w = self.wt("T-8")
        self.r.commit_on(w, "uses_helper.txt", "import helper\n")
        (w / "helper.txt").write_text("forgot to git add\n")
        main0 = sh("git rev-parse main", self.root)
        res = merge.merge_one(self.root, w, cfg=self.cfg)
        self.assertEqual(res.code, merge.CANNOT, res.message)
        self.assertIn("helper.txt", res.message)
        self.assertIn("git add", res.message)
        self.assertEqual(sh("git rev-parse main", self.root), main0)
        # an ignored file is not part of what lands and is not refused; a named exception passes too
        self.r.commit_on(w, ".gitignore", ".agentrykit/state/\n*.log\n")
        (w / "build.log").write_text("x\n")
        self.assertEqual(merge.merge_one(self.root, w, cfg=self.cfg, allow_untracked={"helper.txt"}).code, merge.OK)

    def test_dirty_frozen_nogate(self):
        w = self.wt("T-7")
        self.r.commit_on(w, "d.txt", "1\n")
        (w / "app.txt").write_text("dirty\n")
        self.assertEqual(merge.merge_one(self.root, w, cfg=self.cfg).code, merge.CANNOT)
        sh("git checkout app.txt", w)
        merge.frozen_file(self.root).write_text("release week\n")
        res = merge.merge_one(self.root, w, cfg=self.cfg)
        self.assertEqual(res.code, merge.FROZEN)
        self.assertIn("release week", res.message)
        merge.frozen_file(self.root).unlink()
        cfg = dict(self.cfg, commands=dict(self.cfg["commands"], gate=""))
        self.assertEqual(merge.merge_one(self.root, w, cfg=cfg).code, merge.CANNOT)

    def test_main_moved_during_gate_is_refused(self):
        with self.assertRaises(merge.GitError):
            merge.advance_main(self.root, "main", self.main_head(), "0" * 40)

    def test_train_bisects_out_the_culprit(self):
        for t, f in (("T-10", "a"), ("T-11", "BROKEN"), ("T-12", "c"), ("T-13", "d")):
            self.r.commit_on(self.wt(t), f, "x\n")
        res = merge.merge_train(self.root, ["T-10", "T-11", "T-12", "T-13"], cfg=self.cfg)
        self.assertEqual(res.code, merge.RED, res.message)
        self.assertEqual(res.failed, ["T-11"])
        self.assertEqual(sorted(res.merged), ["T-10", "T-12", "T-13"])
        self.assertFalse((self.root / "BROKEN").exists())
        self.assertTrue(all((self.root / f).exists() for f in "acd"))
        self.assertFalse((self.r.state / "train-wt").exists())

    def test_train_green_and_cli_exit_codes(self):
        for t, f in (("T-20", "a"), ("T-21", "b")):
            self.r.commit_on(self.wt(t), f, "x\n")
        from agentrykit.cli import main
        cwd = os.getcwd()
        try:
            os.chdir(self.root)
            self.assertEqual(main(["merge", "--train", "T-20", "T-21"]), 0)
            self.assertEqual(main(["freeze", "on", "hold"]), 0)
            self.assertEqual(main(["merge", "--train", "T-20"]), merge.FROZEN)
            self.assertEqual(main(["freeze", "off"]), 0)
            self.assertEqual(main(["merge", "--ticket", "T-404"]), merge.CANNOT)
        finally:
            os.chdir(cwd)


if __name__ == "__main__":
    unittest.main()



FLAKE_GATE = "if [ -e b ]; then echo 'FAILED tests/t.py::test_b - boom'; exit 1; fi"


class FlakeRerunTest(unittest.TestCase):
    """A red batch first re-runs only the failed tests on the same merged tree; a pass is a flake: the batch
    lands and the flake goes on a board ticket. A failure again bisects as before."""

    def setUp(self):
        self.r = TempRepo(GATE_CFG)
        self.root = self.r.root
        self.out = self.root.parent / "rerun.txt"

    def tearDown(self):
        self.r.cleanup()

    def cfg_with(self, rerun, **merge_kw):
        cfg = load_config(self.root)
        cfg = dict(cfg, commands=dict(cfg["commands"], gate=FLAKE_GATE, gate_rerun=rerun))
        if merge_kw:
            cfg["merge"] = dict(cfg.get("merge", {}), **merge_kw)
        return cfg

    def train(self, cfg):
        for t, f in (("T-30", "a"), ("T-31", "b")):
            self.r.commit_on(worktree.new(self.root, t, cfg=cfg), f, "x\n")
        return merge.merge_train(self.root, ["T-30", "T-31"], cfg=cfg)

    def flake_tickets(self):
        from agentrykit.board import board_for
        return [t for t in board_for(self.root).all() if t["title"].startswith("flaky test")]

    def test_failed_tests_parsed_from_the_gate_log(self):
        text = ("x\nFAILED tests/a.py::T::test_1 - AssertionError: no\nERROR tests/b.py::test_2\n"
                "FAILED tests/a.py::T::test_1 - again\nERROR tests/c.py - ImportError\n3 failed\n")
        self.assertEqual(merge.failed_tests(text), ["tests/a.py::T::test_1", "tests/b.py::test_2"])
        self.assertEqual(merge.failed_tests("lint: 2 errors\n"), [])

    def test_rerun_command_and_fallback(self):
        cfg = {"commands": {"gate_rerun": "pytest -q {tests}", "targeted_test": "pytest {files}"}}
        self.assertEqual(merge.rerun_command(cfg, ["a.py::t", "b.py::u[x y]"]), "pytest -q a.py::t 'b.py::u[x y]'")
        cfg = {"commands": {"targeted_test": "pytest {files}"}}
        self.assertEqual(merge.rerun_command(cfg, ["a.py::t"]), "pytest a.py::t")
        self.assertEqual(merge.rerun_command({"commands": {"targeted_test": "make test"}}, ["a.py::t"]), "")

    def test_flake_passes_alone_on_the_merged_tree_so_the_batch_lands(self):
        res = self.train(self.cfg_with(f"test -e a && test -e b && echo {{tests}} >> {self.out}"))
        self.assertEqual(res.code, merge.OK, res.message)
        self.assertEqual(sorted(res.merged), ["T-30", "T-31"])
        self.assertEqual(self.out.read_text().split(), ["tests/t.py::test_b"])     # only the failed test, once
        tix = self.flake_tickets()
        self.assertEqual(len(tix), 1)
        self.assertIn("tests/t.py::test_b", tix[0]["title"])
        self.assertIn("T-30", tix[0]["details"])
        ev = [e for e in read_events(self.root) if e.get("kind") == "gate_flake"]
        self.assertEqual(ev[-1]["tests"], ["tests/t.py::test_b"])
        # the same flake again: a note on the open ticket, not a second ticket
        for t, f in (("T-32", "c"), ("T-33", "b2")):
            self.r.commit_on(worktree.new(self.root, t, cfg=load_config(self.root)), f, "x\n")
        self.assertEqual(merge.merge_train(self.root, ["T-32", "T-33"], cfg=self.cfg_with(
            f"echo {{tests}} >> {self.out}")).code, merge.OK)
        tix = self.flake_tickets()
        self.assertEqual(len(tix), 1)
        self.assertIn("T-32", tix[0]["notes"][-1]["text"])

    def test_fails_again_alone_so_it_is_no_flake_and_bisects(self):
        res = self.train(self.cfg_with(f"echo {{tests}} >> {self.out}; exit 1"))
        self.assertEqual(res.code, merge.RED, res.message)
        self.assertEqual(res.failed, ["T-31"])
        self.assertEqual(res.merged, ["T-30"])
        self.assertIn("tests/t.py::test_b", self.out.read_text())
        self.assertEqual(self.flake_tickets(), [])

    def test_no_failed_test_named_bisects_without_a_rerun(self):
        cfg = self.cfg_with(f"echo {{tests}} >> {self.out}")
        cfg["commands"]["gate"] = "test ! -e b"
        res = self.train(cfg)
        self.assertEqual(res.failed, ["T-31"])
        self.assertFalse(self.out.exists())

    def test_two_reruns_must_both_pass(self):
        cnt = self.root.parent / "count"
        res = self.train(self.cfg_with(f"echo x >> {cnt}; test $(wc -l < {cnt}) -lt 2", flake_reruns=2))
        self.assertEqual(res.code, merge.RED, res.message)      # passed once, failed the second time
        self.assertEqual(res.failed, ["T-31"])
        self.assertEqual(self.flake_tickets(), [])

    def test_off_with_zero_reruns(self):
        res = self.train(self.cfg_with(f"echo {{tests}} >> {self.out}", flake_reruns=0))
        self.assertEqual(res.failed, ["T-31"])
        self.assertEqual(self.flake_tickets(), [])     # (the pin step may still run the failed test)
        self.assertEqual([e for e in read_events(self.root) if e.get("kind") == "gate_flake"], [])


class ChangedFilesOptionTest(unittest.TestCase):
    """A main_branch of "--output=x" must be read as a revision, not a git option."""

    def test_main_branch_cannot_be_an_option(self):
        import tempfile
        from agentrykit._ccommon import git
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            git("init", "-q", "-b", "main", cwd=d)
            git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x", cwd=d)
            out = d / "written"
            try:
                merge.changed_files(d, f"--output={out}")
            except Exception:
                pass
            self.assertEqual([p.name for p in d.iterdir() if p.name.startswith("written")], [])


PIN_GATE = "echo full >> ../gate-count; if [ -e b ]; then echo 'FAILED tests/t.py::test_b - boom'; exit 1; fi"


class PinSuspectTest(unittest.TestCase):
    """A train red only on tests that fail with one ticket and pass on main plus the
    others lands the others on that evidence, without another full run, and fails the suspect."""

    def setUp(self):
        self.r = TempRepo(GATE_CFG)
        self.root = self.r.root
        self.count = self.root.parent / "gate-count"

    def tearDown(self):
        self.r.cleanup()

    def train(self, rerun, gate=PIN_GATE, files=(("T-40", "a"), ("T-41", "b"), ("T-42", "c")), **merge_kw):
        cfg = load_config(self.root)
        cfg = dict(cfg, commands=dict(cfg["commands"], gate=gate.replace("../gate-count", str(self.count)),
                                      gate_rerun=rerun))
        if merge_kw:
            cfg["merge"] = dict(cfg.get("merge", {}), **merge_kw)
        for t, f in files:
            self.r.commit_on(worktree.new(self.root, t, cfg=cfg), f, "x\n")
        return merge.merge_train(self.root, [t for t, _ in files], cfg=cfg)

    def pinned(self):
        return [e for e in read_events(self.root) if e.get("kind") == "gate_pinned"]

    def test_suspect_pinned_rest_lands_without_another_full_run(self):
        res = self.train("test ! -e b # {tests}")
        self.assertEqual(res.code, merge.RED, res.message)
        self.assertEqual(res.failed, ["T-41"])
        self.assertEqual(sorted(res.merged), ["T-40", "T-42"])
        self.assertEqual(self.count.read_text().split(), ["full"])        # the full gate ran once
        for f in ("a", "c"):
            self.assertTrue((self.root / f).exists())
        self.assertFalse((self.root / "b").exists())
        ev = self.pinned()
        self.assertEqual(len(ev), 1)
        self.assertEqual((ev[0]["suspect"], ev[0]["tests"]), ("T-41", ["tests/t.py::test_b"]))
        self.assertEqual(sorted(ev[0]["landed"]), ["T-40", "T-42"])
        self.assertIn("T-41", res.message)

    def test_fails_on_every_tree_so_it_bisects(self):
        res = self.train("exit 1 # {tests}")
        self.assertEqual(res.failed, ["T-41"])
        self.assertEqual(sorted(res.merged), ["T-40", "T-42"])
        self.assertGreater(len(self.count.read_text().split()), 1)          # bisect ran the gate again
        self.assertEqual(self.pinned(), [])

    def test_failing_only_with_two_tickets_together_is_no_pin(self):
        """Red only with b and c together: leaving out either passes, but neither fails on main alone."""
        gate = ("echo full >> ../gate-count; if [ -e b ] && [ -e c ]; then "
                "echo 'FAILED tests/t.py::test_b - boom'; exit 1; fi")
        res = self.train("! { test -e b && test -e c; } # {tests}", gate=gate)
        self.assertEqual(res.code, merge.RED, res.message)
        self.assertEqual(self.pinned(), [])
        self.assertGreater(len(self.count.read_text().split()), 1)

    def test_bisect_off_never_pins(self):
        res = self.train("test ! -e b # {tests}", files=(("T-40", "a"), ("T-41", "b")), bisect=False)
        self.assertEqual((res.merged, sorted(res.failed)), ([], ["T-40", "T-41"]))
        self.assertEqual(self.pinned(), [])

    def test_a_failure_it_cannot_rerun_alone_is_no_pin(self):
        gate = PIN_GATE.replace("exit 1", "echo 'ERROR tests/c.py - ImportError'; exit 1")
        res = self.train("test ! -e b # {tests}", gate=gate)
        self.assertEqual(res.failed, ["T-41"])
        self.assertEqual(self.pinned(), [])
        self.assertGreater(len(self.count.read_text().split()), 1)
