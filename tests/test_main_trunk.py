"""The gate's main record follows the project's trunk (project.main_branch), from any worktree.

In a project whose trunk is not "main", `ak doctor` run in a ticket worktree found no .agentrykit/ there (the kit folder
is local, untracked), fell back to "main" and compared a stale local branch with the sha recorded for the trunk."""
import unittest
from unittest import mock

from agentrykit import doctor, merge, owner, ownerstate
from agentrykit._ccommon import load_config
from c_helpers import TempRepo, sh

CFG = '[project]\nmain_branch = "trunk"\n[commands]\ngate = "true"\n[worktree]\ndir = "../wt"\n'


def human():
    return mock.patch.multiple(owner, _tty=lambda s: True, chat_role=lambda env=None: None)


class TrunkBase(unittest.TestCase):
    def setUp(self):
        self.r = TempRepo(CFG)
        self.addCleanup(self.r.cleanup)
        self.root = self.r.root
        sh("git rm -rq --cached .agentrykit && echo .agentrykit/ >> .gitignore && git add -A"
           " && git commit -qm 'kit folder stays local'", self.root)
        self.stale = self.head("main")
        sh("git checkout -q -b trunk && git commit -q --allow-empty -m 'on the trunk'", self.root)
        sh("git branch -f main HEAD~1", self.root)       # local main: an ancestor
        ownerstate.record_main(self.root, self.head("trunk"))
        self.wt = self.r.base / "wt-T-1"
        sh(f"git worktree add -q -b agentrykit/T-1 {self.wt} trunk", self.root)
        self.cfg = load_config(self.root)

    def head(self, ref="trunk"):
        return sh(f"git rev-parse {ref}", self.root)

    def main_check(self, where, cfg=None):
        return next(c for c in doctor.run_checks(where, cfg) if c.name == "main branch")


class ResolverTest(TrunkBase):
    def test_a_worktree_or_no_config_still_checks_the_trunk(self):
        self.assertFalse((self.wt / ".agentrykit").exists())
        self.assertEqual(ownerstate.trunk(self.wt), "trunk")
        for where in (self.wt, self.root):
            c = self.main_check(where)                  # cfg None: what `ak doctor` passed in the worktree
            self.assertEqual((c.status, c.detail), ("ok", "trunk"), (where, c))
            self.assertIsNone(merge.main_problem(where))

    def test_the_record_keeps_the_branch(self):
        self.assertEqual(ownerstate.recorded_branch(self.root), "trunk")
        self.assertIn(" trunk", ownerstate.main_file(self.root).read_text())

    def test_an_old_sha_only_record_still_works(self):
        ownerstate.main_file(self.root).write_text(self.head() + "\n")
        self.assertEqual((ownerstate.recorded_main(self.root), ownerstate.recorded_branch(self.root)),
                         (self.head(), None))
        self.assertEqual(self.main_check(self.wt).status, "ok")
        sh("git commit -q --allow-empty -m 'by hand'", self.root)
        c = self.main_check(self.wt)
        self.assertEqual(c.status, "fail")
        self.assertIn("trunk moved outside the gate", c.detail)


class TrunkChangedTest(TrunkBase):
    def test_a_record_from_another_branch_is_a_trunk_change(self):
        ownerstate.record_main(self.root, self.stale, branch="main")
        c = self.main_check(self.root, None)
        self.assertEqual(c.status, "warn")
        self.assertIn("the trunk changed from main to trunk", c.detail)
        self.assertNotIn("outside the gate", c.detail)
        why = merge.main_problem(self.root)
        self.assertIn("the trunk changed from main to trunk", why)
        self.assertNotIn("outside the gate", why)
        with human():
            self.assertIn("was main at", merge.accept_main(self.root, self.cfg))
        self.assertEqual((ownerstate.recorded_main(self.root), ownerstate.recorded_branch(self.root)),
                         (self.head(), "trunk"))
        self.assertEqual(self.main_check(self.root).status, "ok")


class AcceptOnlyForwardTest(TrunkBase):
    def setUp(self):
        super().setUp()
        self.x = self.head()
        sh("git commit -q --allow-empty -m 'Y'", self.root)
        self.y = self.head()

    def test_forward_is_accepted(self):
        with human():
            merge.accept_main(self.root, self.cfg)
        self.assertEqual(ownerstate.recorded_main(self.root), self.y)

    def test_backwards_is_refused(self):
        ownerstate.record_main(self.root, self.y)
        sh("git reset -q --hard HEAD~1", self.root)    # as after a reset by hand
        with human(), self.assertRaises(merge.GitError) as e:
            merge.accept_main(self.root, self.cfg)
        self.assertIn("behind the recorded", str(e.exception))
        self.assertEqual(ownerstate.recorded_main(self.root), self.y)
        self.assertIn("behind the recorded", merge.main_problem(self.root))   # never accepted by itself either

    def test_unrelated_is_refused(self):
        ownerstate.record_main(self.root, self.y)
        sh("git reset -q --hard HEAD~1 && git commit -q --allow-empty -m 'other history'", self.root)
        with human(), self.assertRaises(merge.GitError) as e:
            merge.accept_main(self.root, self.cfg)
        self.assertIn("does not descend", str(e.exception))
        self.assertEqual(ownerstate.recorded_main(self.root), self.y)

    def test_47_mode_refuses_backwards_too(self):
        ownerstate.record_main(self.root, self.y)
        sh("git reset -q --hard HEAD~1", self.root)
        ownerstate.set_mode47(self.root, True)
        with mock.patch.dict("os.environ", {"AGENTRYKIT_ROLE": "lead", "AGENTRYKIT_NAME": "",
                                            "AGENTRYKIT_TICKET": ""}), self.assertRaises(merge.GitError):
            merge.accept_main(self.root, self.cfg)
        self.assertEqual(ownerstate.recorded_main(self.root), self.y)


if __name__ == "__main__":
    unittest.main()
