"""Engine: ak do, merge, status after a reboot, take/release, the machine
cap, a stopped project, relink, and an ignored new file."""
import contextlib
import datetime as dt
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import board as B
from agentrykit import capacity as CAP
from agentrykit import do as DO
from agentrykit import merge, worktree
from agentrykit._ccommon import load_config, ticket_branch
from c_helpers import TempRepo, sh

CFG = '''
[commands]
gate = "test ! -e BROKEN"
[worktree]
dir = "../wt"
'''


def worker(files, rc=0):
    def run(argv, env, cwd, pidf):
        for name, text in files.items():
            (Path(cwd) / name).write_text(text)
        sh("git add -A && git commit -qm work", cwd)
        return rc
    return run


class DoTest(unittest.TestCase):
    def setUp(self):
        self.repo = TempRepo(CFG)
        self.root = self.repo.root
        self.out: list[str] = []
        self.main0 = sh("git rev-parse main", self.root)

    def tearDown(self):
        self.repo.cleanup()

    def do(self, w, **kw):
        return DO.do(self.root, "Add a health file", worker=w, ask=lambda q: True, show=lambda wt, m: None,
                     log=self.out.append, **kw)

    def test_yes_does_not_merge_the_work_of_a_failed_worker(self):
        rc = self.do(worker({"health.txt": "half\n"}, rc=1), yes=True)
        self.assertEqual(rc, merge.CANNOT, self.out)
        self.assertEqual(sh("git rev-parse main", self.root), self.main0)
        t = B.Board(self.repo.state).all()[-1]
        self.assertEqual(t["status"], "blocked")
        self.assertIn("exit 1", t["notes"][-1]["text"])
        br = ticket_branch(t["id"])
        self.assertEqual(sh(f"git branch --list {br}", self.root).strip(" *+"), br)

    def test_untrusted_gate_refuses_before_the_worker_runs(self):
        ran = []
        with mock.patch.dict(os.environ, {"AGENTRYKIT_TRUST": ""}):
            rc = self.do(lambda *a: ran.append(a) or 0, yes=True)
        self.assertEqual(rc, merge.CANNOT)
        self.assertEqual(ran, [])
        self.assertTrue(any("ak trust" in x for x in self.out), self.out)
        self.assertEqual(B.Board(self.repo.state).all(), [])

    def test_a_stopped_project_is_not_started_by_ak_do(self):
        ran = []
        with mock.patch("agentrykit.stop.is_paused", return_value=True):
            rc = self.do(lambda *a: ran.append(a) or 0, yes=True)
        self.assertEqual(rc, merge.CANNOT)
        self.assertEqual(ran, [])
        self.assertTrue(any("ak resume" in x for x in self.out), self.out)


class MergeTest(unittest.TestCase):
    def setUp(self):
        self.r = TempRepo(CFG)
        self.root = self.r.root
        self.cfg = load_config(self.root)

    def tearDown(self):
        self.r.cleanup()

    def wt(self, tid):
        return worktree.new(self.root, tid, cfg=self.cfg)

    def test_ak_merge_of_a_blocked_tickets_branch_takes_it_out_of_blocked(self):
        board = B.Board(self.r.state)
        tid = board.add("developer", "x", status="blocked")["id"]
        w = self.wt(tid)
        self.r.commit_on(w, "x.txt", "x\n")
        res = merge.merge_one(self.root, w, cfg=self.cfg)
        self.assertEqual(res.code, merge.OK, res.message)
        self.assertEqual(board.get(tid)["status"], "done")

    def test_a_merge_leaves_an_in_progress_ticket_to_its_worker(self):
        board = B.Board(self.r.state)
        tid = board.add("developer", "x", status="in-progress")["id"]
        w = self.wt(tid)
        self.r.commit_on(w, "x.txt", "x\n")
        self.assertEqual(merge.merge_one(self.root, w, cfg=self.cfg).code, merge.OK)
        self.assertEqual(board.get(tid)["status"], "in-progress")

    def test_a_new_file_the_branch_ignores_is_refused(self):
        """TEAM-1 remainder: newmod.py listed in a committed .gitignore merged; main then failed to import it."""
        w = self.wt("T-3")
        self.r.commit_on(w, "app.py", "import newmod\n")
        (w / "newmod.py").write_text("X = 1\n")
        self.r.commit_on(w, ".gitignore", ".agentrykit/state/\nnewmod.py\n")
        main0 = sh("git rev-parse main", self.root)
        res = merge.merge_one(self.root, w, cfg=self.cfg)
        self.assertEqual(res.code, merge.CANNOT, res.message)
        self.assertIn("newmod.py", res.message)
        self.assertNotIn(".gitignore", res.message.split("newmod.py", 1)[1])   # no "list them in .gitignore"
        self.assertEqual(sh("git rev-parse main", self.root), main0)

    def test_build_junk_is_still_not_refused(self):
        w = self.wt("T-4")
        self.r.commit_on(w, ".gitignore", ".agentrykit/state/\n__pycache__/\n*.pyc\n.venv/\nnode_modules/\n")
        self.r.commit_on(w, "a.py", "A = 1\n")
        for p in ("__pycache__/a.cpython-312.pyc", "b.pyc", ".venv/lib/x.py", "node_modules/m/index.js"):
            (w / p).parent.mkdir(parents=True, exist_ok=True)
            (w / p).write_text("x\n")
        res = merge.merge_one(self.root, w, cfg=self.cfg)
        self.assertEqual(res.code, merge.OK, res.message)

    def test_the_untracked_refusal_does_not_suggest_gitignore(self):
        w = self.wt("T-5")
        self.r.commit_on(w, "a.txt", "a\n")
        (w / "helper.txt").write_text("x\n")
        res = merge.merge_one(self.root, w, cfg=self.cfg)
        self.assertEqual(res.code, merge.CANNOT)
        self.assertNotIn(".gitignore", res.message)


class StatusAfterRebootTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.root = d / "acme-app"
        self.root.mkdir()
        self.env = mock.patch.dict(os.environ, {"AGENTRYKIT_ROOT": str(self.root),
                                                "AGENTRYKIT_STATE_DIR": str(d / "state")})
        self.env.start()
        b = B.Board(B.kit_state_dir(self.root))
        self.tid = b.add("developer", "fix the login page")["id"]
        b.claim(self.tid, "dev-1", pane="%7")

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_status_and_summary_say_the_chat_is_gone(self):
        from agentrykit import launch as L
        from agentrykit import up as U
        from agentrykit import watcher as W
        with mock.patch.object(L, "has_session", return_value=False), \
                mock.patch.object(L, "panes", return_value=[]), \
                mock.patch.object(W, "running_pid", return_value=None):
            status = U.status()
            summary = U.summary()
        self.assertIn(self.tid, status.split("no chat", 1)[1] if "no chat" in status else "", status)
        self.assertNotIn("Still running", summary)
        self.assertIn("no chat", summary)

    def test_a_live_chat_still_reads_running(self):
        from agentrykit import launch as L
        from agentrykit import up as U
        with mock.patch.object(L, "panes", return_value=[{"pane": "%7", "ticket": self.tid}]):
            summary = U.summary()
        self.assertIn("Still running", summary)


class TakeReleaseTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "acme-app"
        self.root.mkdir()
        self.env = mock.patch.dict(os.environ, {"AGENTRYKIT_ROOT": str(self.root),
                                                "AGENTRYKIT_STATE_DIR": str(Path(self.tmp.name) / "state")})
        self.env.start()
        self.b = B.Board(B.kit_state_dir(self.root))

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def ak(self, *argv):
        from agentrykit.cli import main
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out), \
                mock.patch("agentrykit.owner.chat_role", return_value=""):
            rc = main(list(argv))
        return rc, out.getvalue()

    def test_release_refuses_a_ticket_nobody_took(self):
        tid = self.b.add("developer", "x")["id"]
        self.b.claim(tid, "dev-1", pane="%7")
        rc, text = self.ak("release", tid)
        self.assertNotEqual(rc, 0, text)
        self.assertIn("not taken", text)
        self.assertEqual(self.b.get(tid)["owner"], "dev-1")

    def test_release_gives_a_taken_ticket_back(self):
        tid = self.b.add("developer", "x")["id"]
        self.b.take(tid, "asha")
        rc, text = self.ak("release", tid)
        self.assertEqual(rc, 0, text)
        self.assertEqual(self.b.get(tid)["status"], "triaged")

    def test_take_stops_the_tickets_live_chat(self):
        from agentrykit import launch as L
        tid = self.b.add("developer", "x")["id"]
        self.b.claim(tid, "dev-1", pane="%7")
        retired = []
        with mock.patch.object(L, "running_workers", return_value=[{"pane": "%7", "ticket": tid}]), \
                mock.patch.object(L, "retire_pane", lambda cfg, pane, reason, grace=120.0: retired.append(pane) or 1):
            rc, text = self.ak("take", tid)
        self.assertEqual(rc, 0, text)
        self.assertEqual(retired, ["%7"])
        self.assertIn("stopping", text)


class MachineCapTest(unittest.TestCase):
    NOW = dt.datetime(2026, 11, 12, 12, 0, tzinfo=dt.timezone.utc)

    def test_rotation_never_runs_more_chats_than_the_cap(self):
        """cap 4, equal projects: the odd slot moves on, but chats already running still count."""
        ps = [CAP.Demand(id=f"p{i}", queued=3) for i in range(3)]
        running = {p.id: 0 for p in ps}
        for k in range(8):
            ps = [CAP.Demand(id=p.id, queued=3, running=running[p.id]) for p in ps]
            slots = CAP.allot(ps, None, {"max_chats": 4}, self.NOW + dt.timedelta(minutes=k * CAP.ROTATE_MIN))
            for i, n in slots.items():          # dispatch starts up to its share, never stops a running chat
                running[i] = max(running[i], n)
            self.assertLessEqual(sum(running.values()), 4, (k, slots, running))


class StoppedProjectTest(unittest.TestCase):
    def test_ak_up_of_a_stopped_project_says_so_and_starts_nothing(self):
        from agentrykit import up as U
        seen = []
        out = io.StringIO()
        with mock.patch("agentrykit.stop.is_paused", return_value=True), \
                mock.patch("agentrykit.board.project_root", return_value=Path("/nowhere")), \
                mock.patch.object(U, "up", lambda **kw: seen.append(kw) or 0), \
                mock.patch.object(U, "preflight", lambda *a, **k: seen.append("preflight") or 0), \
                mock.patch("agentrykit.board.kit_config", return_value={}), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            from agentrykit.cli import build_parser
            a = build_parser().parse_args(["up", "--no-attach"])
            rc = a.func(a)
        self.assertNotEqual(rc, 0)
        self.assertEqual(seen, [])
        self.assertIn("ak resume", out.getvalue())

    def test_a_queued_message_does_not_start_a_stopped_projects_chat(self):
        from agentrykit import home_tick as HT
        snap = {"chat": True, "top_pane": "", "outbox": 2, "paused": True, "stopped": True, "queued": 0, "attention": []}
        self.assertEqual(HT.should_start(snap, 0, None), "")


class RelinkStopsTheOldSessionTest(unittest.TestCase):
    def test_relink_closes_the_old_cockpit(self):
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from agentrykit import launch as L
        from agentrykit import projects as PJ
        from agentrykit import registry as R
        old = R.Project(key="acme-app-1234abcd", root=Path("/gone/acme-app"), name="acme-app", priority="normal")
        killed = []

        def tmux(*args, check=True):
            killed.append(args)
            return ""
        with tempfile.TemporaryDirectory() as d:
            root = Path(d) / "acme-app"
            (root / ".agentrykit").mkdir(parents=True)
            (root / ".agentrykit" / "config.toml").write_text("")
            with mock.patch.object(R, "resolve", return_value=old), \
                    mock.patch.object(R, "rekey", return_value=old), \
                    mock.patch.object(R, "_main_root", side_effect=lambda p: Path(p)), \
                    mock.patch.object(PJ, "_state_of", side_effect=lambda k: Path(d) / "state" / k), \
                    mock.patch.object(L, "_has", side_effect=lambda s: s == "agentrykit-acme-app-1234abcd"), \
                    mock.patch.object(L, "tmux", tmux):
                PJ.relink("acme-app", root)
        self.assertIn(("kill-session", "-t", "=agentrykit-acme-app-1234abcd"), killed)


if __name__ == "__main__":
    unittest.main()
