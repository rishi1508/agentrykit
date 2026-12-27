"""A board asks which project it shows once per folder, not once per ticket and redraw."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import board as B


class RootCacheTest(unittest.TestCase):
    def test_git_is_asked_once_and_again_when_the_project_is_gone(self):
        with tempfile.TemporaryDirectory() as t, mock.patch.dict(os.environ), mock.patch.dict(B._ROOTS, clear=True):
            os.environ.pop("AGENTRYKIT_ROOT", None)
            repo = Path(t).resolve() / "a"
            (repo / "sub").mkdir(parents=True)
            self.assertEqual(B.project_root(repo / "sub"), repo / "sub")    # no project yet: not remembered
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            with mock.patch.object(B.subprocess, "run", side_effect=subprocess.run) as run:
                self.assertEqual([B.project_root(repo / "sub") for _ in range(5)], [repo] * 5)
                self.assertEqual(run.call_count, 1)
                (repo / ".git").rename(repo / "gone")
                self.assertEqual(B.project_root(repo / "sub"), repo / "sub")


if __name__ == "__main__":
    unittest.main()
