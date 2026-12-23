"""A shared ak shim never runs a linked worktree's code (the doctor row: test_doctor.test_shim_on_a_worktree)."""
import tempfile
import unittest
from pathlib import Path

from agentrykit import launch as L
from agentrykit import util


def _git(*args):
    util.run(["git", "-c", "user.email=a@b", "-c", "user.name=a", *args], check=True)


class ShimWorktreeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.main = base / "kit"
        (self.main / "agentrykit").mkdir(parents=True)
        (self.main / "agentrykit" / "__main__.py").write_text("")
        _git("init", "-q", "-b", "main", str(self.main))
        _git("-C", str(self.main), "add", "-A")
        _git("-C", str(self.main), "commit", "-q", "-m", "x")
        self.wt = base / "kit-wt" / "T-1"
        _git("-C", str(self.main), "worktree", "add", "-q", "-b", "T-1", str(self.wt))
        self.state = base / "state"

    def test_worktree_main(self):
        self.assertEqual(L.worktree_main(self.wt), self.main.resolve())
        self.assertIsNone(L.worktree_main(self.main))                 # the main checkout is not a linked worktree
        self.assertIsNone(L.worktree_main(Path(self.tmp.name)))      # not a checkout at all

    def test_shim_from_a_worktree_runs_the_main_checkout(self):
        ak = L.ensure_shim(self.state, self.wt) / "ak"
        self.assertEqual(L.shim_pythonpath(ak), self.main.resolve())
        self.assertNotIn(str(self.wt), ak.read_text())
        L.ensure_shim(self.state, self.main)
        self.assertEqual(L.shim_pythonpath(ak), self.main)
        other = Path(self.tmp.name) / "installed"                     # an installed kit is used as it is
        L.ensure_shim(self.state, other)
        self.assertEqual(L.shim_pythonpath(ak), other)


if __name__ == "__main__":
    unittest.main()
