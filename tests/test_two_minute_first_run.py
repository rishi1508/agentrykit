"""A two-minute first run: init says hello before its first question, never commits
and offers a sample ticket; `ak up` checks the Claude login and the repo's commands first; `ak summary`
says what ran while you were away."""
import contextlib
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_init import NODE, Base, git, make_repo  # noqa: E402

from agentrykit import board as B  # noqa: E402
from agentrykit import init_wizard as W  # noqa: E402
from agentrykit import up as U  # noqa: E402


class InitFirstRunTest(Base):
    def test_a_terminal_first_run_says_welcome_before_the_first_question(self):
        root = make_repo(self.d / "acme", NODE)
        lines = []
        it = iter(["", ""])
        W.run_init(root, interactive=True, inp=lambda q: lines.append(("Q", q)) or (
            "" if q.startswith(W.Q_SAMPLE) else next(it)), out=lambda s: lines.append(("S", s)),
            machine=__import__("test_init").MACHINE, verify=self.fake_verify(), home=self.d / "home")
        first_q = next(i for i, (k, _) in enumerate(lines) if k == "Q")
        said = " ".join(t for k, t in lines[:first_q] if k == "S")
        self.assertIn("Welcome", said)
        self.assertIn("ak up", said)

    def test_no_welcome_without_a_terminal(self):
        root = make_repo(self.d / "acme", NODE)
        self.assertEqual(self.init(root, yes=True), 0, self.out)
        self.assertNotIn("Welcome", self.out)

    def test_init_never_asks_to_commit_and_never_commits(self):
        root = make_repo(self.d / "acme", NODE)
        self.assertEqual(self.init(root, answers=["", ""], interactive=True), 0, self.out)
        self.assertFalse(any("ommit" in q for q in self.asked + self.asked_after), self.asked_after)
        self.assertEqual(git(root, "log", "--oneline").count("\n"), 0)      # still only the first commit
        self.assertEqual(self.status(root), "")
        self.assertIn("Local only", self.out)

    def test_a_sample_ticket_on_yes(self):
        root = make_repo(self.d / "acme", NODE)
        self.assertEqual(self.init(root, answers=["", ""], interactive=True, after={W.Q_SAMPLE: "y"}), 0, self.out)
        rows = B.Board(B.kit_state_dir(root)).all()
        self.assertEqual(len(rows), 1, rows)
        self.assertIn("no code changes", rows[0]["scope"].lower())
        self.assertIn(rows[0]["id"], self.out)

    def test_no_sample_ticket_by_default_or_on_a_re_run(self):
        root = make_repo(self.d / "acme", NODE)
        self.assertEqual(self.init(root, answers=["", ""], interactive=True), 0, self.out)
        self.assertEqual(B.Board(B.kit_state_dir(root)).all(), [])
        self.assertEqual(self.init(root, interactive=True), 0, self.out)
        self.assertFalse(any(q.startswith(W.Q_SAMPLE) for q in self.asked_after), self.asked_after)


class UpPreflightTest(unittest.TestCase):
    def pre(self, logins, trusted=True):
        cfg = {"claude": {"config_dir": ""}}
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out), \
                mock.patch("agentrykit.trust.ensure", return_value=trusted):
            rc = U.preflight(Path("/x"), cfg, login=lambda d: logins.get(d, ("in", "signed in")))
        return rc, out.getvalue()

    def test_signed_out_stops_before_anything_starts(self):
        rc, text = self.pre({"": ("out", "not signed in")})
        self.assertEqual(rc, 1)
        self.assertIn("/login", text)

    def test_unknown_login_does_not_block(self):
        self.assertEqual(self.pre({"": ("unknown", "?")})[0], 0)

    def test_unapproved_commands_do_not_stop_the_team(self):
        self.assertEqual(self.pre({}, trusted=False)[0], 0)

    def test_ak_up_runs_the_preflight_first(self):
        from agentrykit.cli import main
        with mock.patch.object(U, "preflight", return_value=1) as pf, mock.patch.object(U, "up") as up, \
                mock.patch("agentrykit.board.project_root", return_value=Path("/x")), \
                mock.patch("agentrykit.board.kit_config", return_value={}):
            self.assertEqual(main(["up"]), 1)
        pf.assert_called_once()
        up.assert_not_called()


class SummaryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name) / "acme-app"
        root.mkdir()
        p = mock.patch.dict(os.environ, {"AGENTRYKIT_ROOT": str(root), "AGENTRYKIT_STATE_DIR": str(Path(self.tmp.name) / "s")})
        p.start()
        self.addCleanup(p.stop)
        self.board = B.Board(B.kit_state_dir(root))

    def summary(self, *argv):
        from agentrykit.cli import main
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = main(["summary", *argv])
        return rc, out.getvalue()

    def test_nothing_ran(self):
        rc, text = self.summary()
        self.assertEqual(rc, 0)
        self.assertIn("nothing", text.lower())

    def test_what_finished_waits_and_is_blocked(self):
        done = self.board.add("developer", "fix login")["id"]
        self.board.update(done, status="done")
        rev = self.board.add("developer", "new chart")["id"]
        self.board.update(rev, status="review")
        blk = self.board.add("developer", "pay page")["id"]
        self.board.update(blk, status="blocked", note="which gateway? my default: Razorpay")
        rc, text = self.summary()
        self.assertEqual(rc, 0)
        for tid, title in ((done, "fix login"), (rev, "new chart"), (blk, "pay page")):
            self.assertIn(tid, text)
            self.assertIn(title, text)
        self.assertIn("which gateway", text)
        self.assertLess(text.index(blk), text.index(rev))     # what needs you comes first

    def test_it_names_the_owner_command_and_has_one_queued_group(self):
        blk = self.board.add("developer", "pay page")["id"]
        self.board.update(blk, status="blocked", note="which gateway?")
        self.board.add("developer", "fresh one")
        triaged = self.board.add("developer", "triaged one")["id"]
        self.board.update(triaged, status="triaged")
        rc, text = self.summary()
        self.assertIn(f'ak answer {blk}', text)
        self.assertNotIn("ak board requeue", text, "a chat cannot answer; the owner's verb is `ak answer`")
        self.assertNotIn("New (", text)
        self.assertIn("Queued (2):", text)

    def test_older_changes_are_left_out(self):
        tid = self.board.add("developer", "ancient")["id"]
        self.board.update(tid, status="done")
        rc, text = self.summary("--since", "0")
        self.assertNotIn("ancient", text)


if __name__ == "__main__":
    unittest.main()
