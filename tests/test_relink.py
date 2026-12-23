"""A moved project folder: ak notices, and `ak projects relink` brings its board along."""
import contextlib
import io
import os
import shutil
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_registry import Base as _Base  # noqa: E402

from agentrykit import board as B  # noqa: E402
from agentrykit import config as C  # noqa: E402
from agentrykit import doctor as Dr  # noqa: E402
from agentrykit import projects as PJ  # noqa: E402
from agentrykit import registry as R  # noqa: E402
from agentrykit import util  # noqa: E402
from agentrykit.cli import main  # noqa: E402


class RelinkTest(_Base):
    def setUp(self):
        super().setUp()
        self.old = self.repo("acme-app")
        self.init(self.old)
        R.set_priority("acme-app", "high")
        B.Board(B.kit_state_dir(self.old)).add("developer", "fix the login page")
        self.old_state = util.state_dir(self.old, create=False)
        self.new = self.d / "work" / "acme-app-2"
        self.new.parent.mkdir()

    def move(self) -> Path:
        shutil.move(str(self.old), str(self.new))
        return self.new

    def ak(self, *argv, cwd=None):
        out, err = io.StringIO(), io.StringIO()
        here = os.getcwd()
        os.chdir(cwd or self.new)
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = main(list(argv))
        finally:
            os.chdir(here)
        return rc, out.getvalue() + err.getvalue()

    def test_a_moved_folder_is_noticed(self):
        self.assertIsNone(PJ.moved_from(self.old), "nothing moved yet")
        new = self.move()
        self.assertEqual(PJ.board_counts(new)["open"], 0, "the board looks empty from the new place")
        was = PJ.moved_from(new)
        self.assertIsNotNone(was)
        self.assertEqual(was.root, self.old)

    def test_relink_brings_the_board_and_the_registry_row(self):
        new = self.move()
        rc, text = self.ak("projects", "relink")
        self.assertEqual(rc, 0, text)
        self.assertIn(str(self.old), text)
        self.assertEqual(PJ.board_counts(new)["open"], 1)
        rows = R.load()
        self.assertEqual([(p.root, p.priority, p.missing) for p in rows], [(new.resolve(), "high", False)])
        self.assertFalse(self.old_state.exists(), "the old state folder moved, it was not copied")
        self.assertIsNone(PJ.moved_from(new))
        rc, text = self.ak("projects", "relink")
        self.assertEqual(rc, 0, text)
        self.assertIn("nothing to relink", text)

    def test_relink_works_after_the_new_place_was_registered_by_itself(self):
        new = self.move()
        R.ensure(new)                                    # e.g. `ak up` there registered it, with an empty board
        B.Board(B.kit_state_dir(new)).all()
        rc, text = self.ak("projects", "relink")
        self.assertEqual(rc, 0, text)
        self.assertEqual(PJ.board_counts(new)["open"], 1)
        self.assertEqual([(p.root, p.priority) for p in R.load()], [(new.resolve(), "high")])

    def test_relink_refuses_to_bury_tickets_made_at_the_new_place(self):
        new = self.move()
        B.Board(B.kit_state_dir(new)).add("developer", "made after the move")
        rc, text = self.ak("projects", "relink")
        self.assertEqual(rc, 2, text)
        self.assertIn("already has 1 ticket", text)
        self.assertTrue(self.old_state.exists())
        self.assertEqual(PJ.board_counts(new)["open"], 1)

    def test_relink_by_name_and_path_from_anywhere(self):
        new = self.move()
        rc, text = self.ak("projects", "relink", "acme-app", str(new), cwd=self.d)
        self.assertEqual(rc, 0, text)
        self.assertEqual(PJ.board_counts(new)["open"], 1)

    def test_linked_worktrees_work_again(self):
        wt = self.d / "acme-app-wt" / "T-1"
        util.run(["git", "-C", str(self.old), "worktree", "add", "-q", "-b", "ak/T-1", str(wt)], check=True)
        new = self.move()
        self.assertNotEqual(util.run(["git", "-C", str(wt), "status"], check=False).returncode, 0)
        rc, text = self.ak("projects", "relink")
        self.assertEqual(rc, 0, text)
        self.assertEqual(util.run(["git", "-C", str(wt), "status"], check=False).returncode, 0, text)

    def test_the_list_and_doctor_say_how_to_fix_it(self):
        new = self.move()
        self.assertIn("ak projects relink", PJ.render(PJ.rows()))
        checks = [c for c in Dr.run_checks(new, C.load(new)) if "relink" in (c.fix or "")]
        self.assertEqual(len(checks), 1, [c.name for c in Dr.run_checks(new, C.load(new))])
        self.assertEqual(checks[0].status, "fail")
        self.ak("projects", "relink")
        self.assertEqual([c for c in Dr.run_checks(new, C.load(new)) if "relink" in (c.fix or "")], [])


if __name__ == "__main__":
    unittest.main()
