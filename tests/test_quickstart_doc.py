"""QUICKSTART says what the kit really does (P2 lifecycle)."""
import re
import unittest
from pathlib import Path

from agentrykit import config as C

DOC = (Path(__file__).resolve().parent.parent / "docs" / "QUICKSTART.md").read_text()


class QuickstartTest(unittest.TestCase):
    def test_the_ticked_roles_are_the_ones_the_prompt_ticks(self):
        m = re.search(r"one list of every role with ([^.]*?) already ticked", DOC.replace("\n", " "))
        self.assertTrue(m, "the roles sentence is gone")
        named = set(re.findall(r"[a-z]+", m.group(1))) - {"and"}
        self.assertEqual(named, set(C.default_roles("solo")))

    def test_worktrees_are_next_to_the_repo(self):
        self.assertIn("-wt/", DOC)
        self.assertNotRegex(DOC, r"locks and worktrees live outside the repo, under")

    def test_no_bare_tmux_attach(self):
        # the cockpit runs on the kit's own tmux socket; plain `tmux attach` goes to the default server
        self.assertNotRegex(DOC, r"(?m)^tmux attach")

    def test_the_install_test_exists_and_the_doc_names_it(self):
        root = Path(__file__).resolve().parent.parent
        self.assertTrue((root / "tools" / "install-test.sh").is_file())
        self.assertIn("tools/install-test.sh", DOC)


if __name__ == "__main__":
    unittest.main()
