import os
import unittest
from pathlib import Path

from agentrykit import board as B
from agentrykit import do as DO
from agentrykit import merge
from agentrykit._ccommon import ticket_branch
from c_helpers import TempRepo, sh

CFG = '''
[commands]
gate = "test ! -e BROKEN"
[worktree]
dir = "../wt"
'''


def fake_worker(files: dict[str, str], commit: bool = True, seen: dict | None = None):
    """Stands in for claude: writes files in its worktree, commits (or not), exits 0."""
    def run(argv, env, cwd, pidf):
        if seen is not None:
            seen.update(argv=argv, env=env, cwd=Path(cwd))
        for name, text in files.items():
            (Path(cwd) / name).write_text(text)
        if commit:
            sh("git add -A && git commit -qm work", cwd)
        return 0
    return run


class DoTest(unittest.TestCase):
    def setUp(self):
        self.repo = TempRepo(CFG)
        self.root = self.repo.root
        self.out: list[str] = []
        self.main0 = sh("git rev-parse main", self.root)

    def tearDown(self):
        self.repo.cleanup()

    def do(self, worker, answer=None, **kw):
        asked = []

        def ask(q):
            asked.append(q)
            return bool(answer)
        shown = lambda wt, main: self.out.append(sh(f"git diff --stat {main}...HEAD", wt))  # noqa: E731
        rc = DO.do(self.root, "Add a health file", worker=worker, ask=ask, show=shown, log=self.out.append, **kw)
        return rc, asked

    def ticket(self) -> dict:
        return B.Board(self.repo.state).all()[-1]

    def worktrees(self) -> int:
        return len(sh("git worktree list", self.root).splitlines())

    def test_happy_path_merges_and_cleans_up(self):
        seen: dict = {}
        rc, asked = self.do(fake_worker({"health.txt": "ok\n"}, seen=seen), answer=True)
        self.assertEqual(rc, merge.OK, self.out)
        self.assertEqual(len(asked), 1)
        self.assertTrue(any("health.txt" in line for line in self.out))  # the diff was shown before asking
        self.assertEqual((self.root / "health.txt").read_text(), "ok\n")  # main's checkout followed
        t = self.ticket()
        self.assertEqual((t["status"], t["from"]), ("done", "ak do"))
        self.assertEqual(self.worktrees(), 1)
        self.assertEqual(sh("git branch --list 'ak/*'", self.root), "")
        # the worker got the one-shot packet in its worktree, with the env `ak retire` needs
        self.assertIn("ONE-SHOT", seen["argv"][-1])
        self.assertIn(t["id"], seen["argv"][-1])
        self.assertEqual(seen["env"]["AGENTRYKIT_ONESHOT"], "1")
        self.assertEqual(seen["env"]["AGENTRYKIT_TICKET"], t["id"])
        self.assertNotEqual(seen["cwd"].resolve(), self.root.resolve())

    def test_decline_leaves_main_untouched_and_cleans_up(self):
        rc, _ = self.do(fake_worker({"health.txt": "ok\n"}), answer=False)
        self.assertEqual(rc, DO.DECLINED)
        self.assertEqual(sh("git rev-parse main", self.root), self.main0)
        self.assertFalse((self.root / "health.txt").exists())
        self.assertEqual(self.worktrees(), 1)
        t = self.ticket()
        self.assertEqual(t["status"], "parked")
        br = ticket_branch(t["id"])
        self.assertEqual(sh(f"git branch --list {br}", self.root).strip(" *"), br)  # work kept on its branch

    def test_gate_failure_leaves_main_untouched(self):
        rc, _ = self.do(fake_worker({"BROKEN": "x\n"}), answer=True)
        self.assertEqual(rc, merge.RED, self.out)
        self.assertEqual(sh("git rev-parse main", self.root), self.main0)
        self.assertEqual(self.worktrees(), 1)
        self.assertEqual(self.ticket()["status"], "blocked")

    def test_yes_skips_the_question_and_commits_leftovers(self):
        rc, asked = self.do(fake_worker({"health.txt": "ok\n"}, commit=False), yes=True)
        self.assertEqual(rc, merge.OK, self.out)
        self.assertEqual(asked, [])
        self.assertIn("left uncommitted", sh("git log -1 --format=%s main", self.root))

    def test_leftovers_skip_what_the_setup_step_made(self):
        cfg = CFG.replace("[commands]", '[commands]\nworktree_setup = "echo x > setup.out"')
        self.repo.write_config(cfg)
        sh("git commit -qam setup", self.root)
        rc, _ = self.do(fake_worker({"health.txt": "ok\n"}, commit=False), yes=True)
        self.assertEqual(rc, merge.OK, self.out)
        files = sh("git show --name-only --format= main", self.root).split()
        self.assertEqual(files, ["health.txt"])

    def test_leftover_edit_of_a_tracked_file_is_committed(self):
        """The line " M app.txt" lost its leading space to strip() and became "pp.txt" (pathspec error, ticket blocked)."""
        rc, _ = self.do(fake_worker({"app.txt": "v2\n", "brand new.txt": "x\n"}, commit=False), yes=True)
        self.assertEqual(rc, merge.OK, self.out)
        self.assertEqual(sorted(sh("git show --name-only --format= main", self.root).splitlines()),
                         ["app.txt", "brand new.txt"])
        self.assertEqual(sh("git show main:app.txt", self.root), "v2")

    def test_porcelain_paths_survive_spaces_and_renames(self):
        sh("git mv app.txt 'moved app.txt' && echo z > ' lead.txt'", self.root)
        paths = DO._leftover_paths(self.root, set())
        self.assertEqual(paths, [" lead.txt", "moved app.txt"])

    def test_no_changes(self):
        rc, asked = self.do(fake_worker({}, commit=False), answer=True)
        self.assertEqual(rc, merge.OK)
        self.assertEqual(asked, [])
        self.assertEqual(self.ticket()["status"], "done")
        self.assertEqual(self.worktrees(), 1)

    def test_worker_failure_with_no_changes_is_blocked_not_done(self):
        """SOLO-1: "Invalid API key", exit 1, nothing changed: that is a failure, not finished work."""
        def broken(argv, env, cwd, pidf):
            return 1
        rc, asked = self.do(broken, yes=True)
        self.assertEqual(rc, merge.CANNOT, self.out)
        t = self.ticket()
        self.assertEqual(t["status"], "blocked")
        self.assertIn("exit 1", t["notes"][-1]["text"])
        self.assertFalse(any("nothing to merge" in line for line in self.out), self.out)

    def test_failed_final_commit_keeps_the_worktree_and_the_work(self):
        """TEAM-20: a pre-commit hook that fails must not cost the worker's uncommitted files."""
        hook = self.root / ".git" / "hooks" / "pre-commit"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\necho 'lint failed' >&2\nexit 1\n")
        hook.chmod(0o755)
        seen: dict = {}
        rc, _ = self.do(fake_worker({"health.txt": "ok\n"}, commit=False, seen=seen), yes=True)
        self.assertEqual(rc, merge.CANNOT, self.out)
        wt = seen["cwd"]
        self.assertEqual((wt / "health.txt").read_text(), "ok\n")  # the work is still on disk
        self.assertEqual(self.worktrees(), 2)
        t = self.ticket()
        self.assertEqual(sh(f"git branch --list {ticket_branch(t['id'])}", self.root).strip(" *+"),
                         ticket_branch(t["id"]))
        self.assertEqual(t["status"], "blocked")
        self.assertIn(str(wt), t["notes"][-1]["text"])  # the board says where the work is
        self.assertTrue(any("kept" in line and str(wt) in line for line in self.out), self.out)
        self.assertEqual(sh("git rev-parse main", self.root), self.main0)

    def test_no_gate_refuses_before_starting_a_worker(self):
        (self.root / ".agentrykit" / "config.toml").write_text('[worktree]\ndir = "../wt"\n')
        ran = []
        rc, _ = self.do(lambda *a: ran.append(a) or 0, answer=True)
        self.assertEqual(rc, merge.CANNOT)
        self.assertEqual(ran, [])
        self.assertEqual(B.Board(self.repo.state).all(), [])

    def test_real_runner_with_fake_claude(self):
        """run_worker: the foreground process gets the argv and the pid file exists while it runs."""
        bin_ = self.repo.base / "bin"
        bin_.mkdir()
        claude = bin_ / "claude"
        claude.write_text('#!/bin/sh\nfor i in 1 2 3 4 5 6 7 8 9 10; do test -s "$PIDF" && break; sleep 0.2; done\n'
                          'test -s "$PIDF" && echo hi > made.txt\n')
        claude.chmod(0o755)
        pidf = self.repo.state / "oneshot" / "T-9.pid"
        env = {**os.environ, "PATH": f"{bin_}{os.pathsep}{os.environ['PATH']}", "PIDF": str(pidf)}
        rc = DO.run_worker(["claude", "x"], env, self.root, pidf)
        self.assertEqual(rc, 0)
        self.assertEqual((self.root / "made.txt").read_text(), "hi\n")
        self.assertFalse(pidf.exists())


class RetireOneShotTest(unittest.TestCase):
    def test_refuses_without_an_ak_do_worker(self):
        import tempfile
        from unittest import mock
        from agentrykit import launch as L
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {
                "AGENTRYKIT_ONESHOT": "1", "AGENTRYKIT_TICKET": "T-1", "AGENTRYKIT_STATE_DIR": d}):
            os.environ.pop("TMUX_PANE", None)
            (Path(d) / "oneshot").mkdir()
            (Path(d) / "oneshot" / "T-1.pid").write_text(str(os.getpid()))   # alive, but not claude
            self.assertEqual(L._retire_oneshot(0), 2)

if __name__ == "__main__":
    unittest.main()
