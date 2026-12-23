"""The main checkout has an uncommitted change to a file the fast-forward changes (an
owner's .gitignore edit). ak merge must stop with a non-zero exit and say why, where and which files; the event and
the board note keep every file name; main's ref and the checkout stay as they were; the owner's change is untouched.
An uncommitted change to a file the merge does not touch still lets it land."""
import contextlib
import io
import os
import unittest
from unittest import mock

from agentrykit import merge, worktree
from agentrykit._ccommon import load_config, read_events
from c_helpers import TempRepo, sh

CFG = '''
[commands]
gate = "true"
[worktree]
dir = "../wt"
'''

OWNER_EDIT = ".agentrykit/state/\n*.pk8\n"


class DirtyMainCheckoutTest(unittest.TestCase):
    def setUp(self):
        self.r = TempRepo(CFG)
        self.root = self.r.root
        self.cfg = load_config(self.root)

    def tearDown(self):
        self.r.cleanup()

    def wt(self, t):
        return worktree.new(self.root, t, cfg=self.cfg)

    def main(self):
        return sh("git rev-parse main", self.root)

    def ticket_changing_gitignore(self, t):
        w = self.wt(t)
        (w / "notes.txt").write_text("n\n")
        self.r.commit_on(w, ".gitignore", ".agentrykit/state/\nshipped.log\n")
        return w

    def assert_refused(self, res, before, status, *files):
        self.assertEqual(res.code, merge.CANNOT, res.message)
        self.assertEqual(len(res.message.splitlines()), 1, res.message)   # one line: nothing cut off
        for f in files:
            self.assertIn(f, res.message)
        self.assertIn(str(self.root), res.message)
        self.assertIn("uncommitted", res.message)
        self.assertEqual(self.main(), before, "main's ref did not move")
        self.assertEqual(sh("git rev-parse HEAD", self.root), before, "the checkout did not move")
        self.assertEqual(sh("git status --porcelain", self.root), status, "the owner's changes are untouched")
        self.assertEqual((self.root / ".gitignore").read_text(), OWNER_EDIT)
        ev = [e for e in read_events(self.root) if e["kind"] == "main_checkout_dirty"]
        self.assertEqual(ev[-1]["files"], sorted(files))
        self.assertEqual(ev[-1]["path"], str(self.root))
        res_ev = [e for e in read_events(self.root) if e["kind"] == "merge_result"][-1]
        self.assertEqual(res_ev["result"], "CANNOT")
        for f in files:
            self.assertIn(f, res_ev["message"])

    def test_single_merge_is_refused_with_the_files_and_the_checkout(self):
        w = self.ticket_changing_gitignore("T-1")
        (self.root / ".gitignore").write_text(OWNER_EDIT)
        (self.root / "notes.txt").write_text("the owner's own\n")   # untracked: the merge adds it
        before, status = self.main(), sh("git status --porcelain", self.root)
        with mock.patch("agentrykit.merge.board_note") as note:
            res = merge.merge_one(self.root, w, cfg=self.cfg)
        self.assert_refused(res, before, status, ".gitignore", "notes.txt")
        self.assertEqual((self.root / "notes.txt").read_text(), "the owner's own\n")
        text = note.call_args.args[2]
        self.assertIn(".gitignore", text)
        self.assertIn("notes.txt", text)

    def test_train_is_refused_the_same_way(self):
        self.ticket_changing_gitignore("T-2")
        (self.root / ".gitignore").write_text(OWNER_EDIT)
        before, status = self.main(), sh("git status --porcelain", self.root)
        res = merge.merge_train(self.root, ["T-2"], cfg=self.cfg)
        self.assert_refused(res, before, status, ".gitignore")

    def test_cli_exits_non_zero_and_names_the_file(self):
        self.ticket_changing_gitignore("T-3")
        (self.root / ".gitignore").write_text(OWNER_EDIT)
        from agentrykit.cli import main
        cwd, err = os.getcwd(), io.StringIO()
        try:
            os.chdir(self.root)
            with contextlib.redirect_stderr(err):
                rc = main(["merge", "--ticket", "T-3"])
        finally:
            os.chdir(cwd)
        self.assertEqual(rc, merge.CANNOT)
        self.assertIn(".gitignore", err.getvalue())
        self.assertIn(str(self.root), err.getvalue())

    def test_an_unrelated_uncommitted_change_still_lands(self):
        w = self.wt("T-4")
        self.r.commit_on(w, "a.txt", "a\n")
        (self.root / "app.txt").write_text("the owner's edit\n")
        res = merge.merge_one(self.root, w, cfg=self.cfg)
        self.assertEqual(res.code, merge.OK, res.message)
        self.assertEqual(self.main(), sh("git rev-parse HEAD", w))
        self.assertEqual(sh("git rev-parse HEAD", self.root), self.main(), "the checkout followed")
        self.assertEqual((self.root / "app.txt").read_text(), "the owner's edit\n")
        self.assertTrue((self.root / "a.txt").exists())

    def test_git_refusing_anyway_keeps_every_line_on_one(self):
        """A change the check cannot see (made between the check and git's merge): git's own lines, on one."""
        w = self.ticket_changing_gitignore("T-5")
        before = self.main()
        new = sh("git rev-parse HEAD", w)
        (self.root / ".gitignore").write_text(OWNER_EDIT)
        with mock.patch("agentrykit.merge._dirty_overlap", return_value=[]), \
                self.assertRaises(merge.GitError) as cm:
            merge.advance_main(self.root, "main", new, before)
        self.assertEqual(len(str(cm.exception).splitlines()), 1)
        self.assertIn(".gitignore", str(cm.exception))
        self.assertIn(str(self.root), str(cm.exception))
        self.assertEqual(self.main(), before)

    # the same refusal before the gate slot, so a blocked merge does not spend its gate (~20 min)

    def test_single_merge_is_refused_before_the_gate_slot(self):
        w = self.ticket_changing_gitignore("T-6")
        (self.root / ".gitignore").write_text(OWNER_EDIT)
        before, status = self.main(), sh("git status --porcelain", self.root)
        with mock.patch("agentrykit.merge.slots.acquire") as slot, mock.patch("agentrykit.merge.board_note") as note:
            res = merge.merge_one(self.root, w, cfg=self.cfg)
        slot.assert_not_called()
        self.assert_refused(res, before, status, ".gitignore")
        self.assertIn(".gitignore", note.call_args.args[2])

    def test_train_is_refused_before_the_gate_slot(self):
        self.ticket_changing_gitignore("T-7")
        (self.root / ".gitignore").write_text(OWNER_EDIT)
        before, status = self.main(), sh("git status --porcelain", self.root)
        with mock.patch("agentrykit.merge.slots.acquire") as slot:
            res = merge.merge_train(self.root, ["T-7"], cfg=self.cfg)
        slot.assert_not_called()
        self.assert_refused(res, before, status, ".gitignore")

    def test_a_file_only_main_changed_since_the_branch_does_not_block(self):
        """Only what the ticket changes counts: main's own newer commits are already in the checkout."""
        w = self.wt("T-8")
        self.r.commit_on(w, "a.txt", "a\n")
        (self.root / "app.txt").write_text("v2\n")
        sh("git add app.txt && git commit -q -m app2", self.root)
        (self.root / "app.txt").write_text("the owner's edit\n")
        self.assertIsNone(merge._dirty_before_gate(self.root, "main", [sh("git rev-parse HEAD", w)]))


if __name__ == "__main__":
    unittest.main()
