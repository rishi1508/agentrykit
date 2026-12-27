import contextlib
import datetime as dt
import io
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path

from agentrykit import board as B
from agentrykit.cli import main


class BoardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name)
        self.b = B.Board(self.state)

    def tearDown(self):
        self.tmp.cleanup()

    def test_add_writes_one_file_per_ticket(self):
        t1 = self.b.add("developer", "one")
        t2 = self.b.add("developer", "two", scope="s")
        self.assertEqual((t1["id"], t2["id"]), ("T-1", "T-2"))
        files = sorted(p.name for p in (self.state / "board").glob("T-*.json"))
        self.assertEqual(files, ["T-1.json", "T-2.json"])
        self.assertEqual(self.b.get("2")["scope"], "s")

    def test_bad_values_rejected(self):
        with self.assertRaises(B.BoardError):
            self.b.add("developer", "x", status="queued")
        with self.assertRaises(B.BoardError):
            self.b.add("developer", "x", priority="P9")
        with self.assertRaises(B.BoardError):
            self.b.get("X-1")

    def test_notes_append_only_and_checkpoint(self):
        t = self.b.add("developer", "x")
        self.b.update(t["id"], note="first")
        t = self.b.update(t["id"], checkpoint="branch ak-x, tests green, next: docs", status="in-progress")
        texts = [n["text"] for n in t["notes"]]
        self.assertIn("first", texts)
        self.assertIn("status new -> in-progress", texts)
        self.assertTrue(texts[-1].startswith("CHECKPOINT: "))
        self.assertEqual(t["checkpoint"]["text"], "branch ak-x, tests green, next: docs")

    def test_claim_requeue_next_order(self):
        a = self.b.add("developer", "old P1")
        c = self.b.add("developer", "new P0", priority="P0")
        self.b.add("reviewer", "other role")
        self.assertEqual(self.b.next("developer")["id"], c["id"])
        self.b.claim(c["id"], "dev 1")
        with self.assertRaises(B.BoardError):
            self.b.claim(c["id"], "dev 2")
        self.assertEqual(self.b.next("developer")["id"], a["id"])
        t = self.b.requeue(c["id"], "pane gone")
        self.assertEqual((t["status"], t["owner"], t["claim"]), ("triaged", "", None))
        self.assertEqual(self.b.next("developer")["id"], c["id"])

    def test_requeue_with_a_parked_note_parks_it(self):   # queued, dispatch restarted it within seconds
        from agentrykit import dispatch as D
        cfg = {"limits": {}, "roles": {"developer": {"max": 2}}}
        for i, note in enumerate(("parked (waiting on): site publisher", "Parked (waiting on the site publisher)",
                                  "  PARKED (Waiting On: hub)")):
            t = self.b.add("developer", f"x{i}")
            self.b.claim(t["id"], "dev")
            t = self.b.requeue(t["id"], note, wait_browser=True)
            self.assertEqual((t["status"], t["owner"], t["claim"]), ("parked", "", None))
            self.assertEqual(t["notes"][-1]["text"], B.clean_text(note))
            self.assertTrue(t["needs_browser"])
        self.assertEqual(self.b.queued(), [])
        self.assertEqual(D.decide(D.Inputs(self.b.queued(), [], [], cfg, live_panes=set())), [])
        t = self.b.requeue(self.b.add("developer", "y")["id"], "parked for now")   # not "waiting on": a plain requeue
        self.assertEqual(t["status"], "triaged")
        self.assertNotEqual(D.decide(D.Inputs(self.b.queued(), [], [], cfg, live_panes=set())), [])

    def test_take_sticks_through_dispatch_and_release_gives_back(self):   # TEAM-5
        from agentrykit import dispatch as D
        t = self.b.add("developer", "x")
        c = self.b.claim(t["id"], "acme Developer · T-1")
        c["claim"]["pane"] = "%7"
        self.b._write(c)
        t = self.b.take("T-1", "asha")
        self.assertEqual((t["status"], t["owner"], t["claim"]["pane"]), ("in-progress", "asha", ""))
        inp = D.Inputs(self.b.queued(), [x for x in self.b.all() if x["status"] == "in-progress"], [],
                       {"limits": {}, "roles": {"developer": {"max": 2}}}, live_panes=set())
        self.assertEqual(D.decide(inp), [], "the old chat is gone: still not requeued, no agent started")
        q = self.b.add("developer", "queued one")
        self.b.take(q["id"], "asha")
        self.assertEqual(self.b.queued(), [])
        t = self.b.requeue("T-1", "released by asha")
        self.assertEqual([x["id"] for x in self.b.queued()], ["T-1"])
        self.b.update("T-1", status="done")
        with self.assertRaisesRegex(B.BoardError, "is done"):
            self.b.take("T-1")

    def test_add_with_id_and_renumber(self):
        self.b.add("developer", "a")
        m = self.b.add("developer", "theirs", tid="T-5", mirror="github#9")
        self.assertEqual((m["id"], m["mirror"]), ("T-5", "github#9"))
        self.assertEqual(self.b.add("developer", "b")["id"], "T-6")
        with self.assertRaisesRegex(B.BoardError, "already on this board"):
            self.b.add("developer", "c", tid="T-1")
        r = self.b.renumber("T-1", why="T-1 is issue #4")
        self.assertEqual(r["id"], "T-7")
        self.assertEqual(self.b.renumber("T-6", after=11)["id"], "T-12")
        self.assertEqual([t["id"] for t in self.b.all()], ["T-5", "T-7", "T-12"])
        self.assertEqual([t["id"] for t in self.b.queued()], ["T-7", "T-12"], "a mirror is never queued")

    def test_concurrent_claims_only_one_wins(self):
        t = self.b.add("developer", "x")
        wins = []

        def go(i):
            try:
                B.Board(self.state).claim(t["id"], f"dev {i}")
                wins.append(i)
            except B.BoardError:
                pass
        th = [threading.Thread(target=go, args=(i,)) for i in range(8)]
        [x.start() for x in th]
        [x.join() for x in th]
        self.assertEqual(len(wins), 1)

    def test_concurrent_adds_get_unique_ids(self):
        ids = []
        lock = threading.Lock()

        def go():
            t = B.Board(self.state).add("developer", "x")
            with lock:
                ids.append(t["id"])
        th = [threading.Thread(target=go) for _ in range(10)]
        [x.start() for x in th]
        [x.join() for x in th]
        self.assertEqual(len(set(ids)), 10)

    def test_archive_moves_old_done(self):
        t = self.b.add("developer", "x")
        self.b.update(t["id"], status="done")
        self.assertEqual(self.b.archive(at=dt.datetime.now().astimezone()), [])
        later = dt.datetime.now().astimezone() + dt.timedelta(days=4)
        self.assertEqual(self.b.archive(at=later), [t["id"]])
        self.assertEqual(self.b.all(), [])
        self.assertEqual(self.b.get(t["id"])["status"], "done")  # still readable
        self.assertEqual(self.b.add("developer", "y")["id"], "T-2")  # ids never reused

    def test_render(self):
        t = self.b.add("developer", "x", scope="do it")
        self.b.update(t["id"], checkpoint="half way")
        out = B.render_ticket(self.b.get(t["id"]))
        self.assertIn("SCOPE:\ndo it", out)
        self.assertIn("CHECKPOINT", out)
        self.assertIn("T-1", B.render_list(self.b.all()))


class AttachTest(unittest.TestCase):
    """Evidence: types, size cap, count cap, diff ref, archive."""

    def setUp(self):
        from agentrykit import attachments as A
        self.A = A
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.b = B.Board(self.root / "state")
        self.t = self.b.add("developer", "ui work")["id"]

    def tearDown(self):
        self.tmp.cleanup()

    def file(self, name, size=10):
        p = self.root / name
        p.write_bytes(b"x" * size)
        return p

    def test_types_copied_and_recorded(self):
        t = self.A.attach(self.b, self.t, [self.file("Dark.PNG"), self.file("run.mp4"), self.file("gate.log")],
                          caption="390 px", by="dev")
        self.assertEqual([(a["file"], a["kind"], a["caption"], a["by"]) for a in t["attachments"]],
                         [("Dark.PNG", "image", "390 px", "dev"), ("run.mp4", "video", "390 px", "dev"),
                          ("gate.log", "text", "390 px", "dev")])
        d = self.b.dir / "attachments" / self.t
        self.assertEqual(sorted(p.name for p in d.iterdir()), ["Dark.PNG", "gate.log", "run.mp4"])
        # same name again gets a suffix, not an overwrite
        t = self.A.attach(self.b, self.t, [self.file("Dark.PNG", 3)])
        self.assertEqual(t["attachments"][-1]["file"], "Dark-2.PNG")
        self.assertEqual((d / "Dark.PNG").stat().st_size, 10)

    def test_bad_type_or_missing_attaches_nothing(self):
        for bad in ([self.file("ok.png"), self.file("evil.sh")], [self.root / "nope.png"], []):
            with self.assertRaises(B.BoardError):
                self.A.attach(self.b, self.t, bad)
        self.assertNotIn("attachments", self.b.get(self.t))
        self.assertFalse((self.b.dir / "attachments" / self.t).exists())

    def test_size_cap(self):
        big = self.file("big.webm", 1024 * 1024 + 1)
        with self.assertRaisesRegex(B.BoardError, "1 MB"):
            self.A.attach(self.b, self.t, [big], max_mb=1)
        self.A.attach(self.b, self.t, [self.file("fits.webm", 1024 * 1024)], max_mb=1)

    def test_count_cap(self):
        self.A.attach(self.b, self.t, [self.file(f"s{i}.png") for i in range(9)])
        with self.assertRaisesRegex(B.BoardError, "at most 10"):
            self.A.attach(self.b, self.t, [self.file("a.png"), self.file("b.png")])
        t = self.A.attach(self.b, self.t, [self.file("last.png")])
        self.assertEqual(len(t["attachments"]), 10)

    def test_diff_ref(self):
        import subprocess
        repo = self.root / "repo"
        repo.mkdir()
        git = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True)  # noqa: E731
        git("init", "-q", "-b", "main")
        git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "--allow-empty", "-m", "x")
        git("branch", "ak-t1")
        with self.assertRaises(B.BoardError):
            self.A.attach_diff(self.b, self.t, "no-such-branch", root=repo)
        self.A.attach_diff(self.b, self.t, "ak-t1", root=repo)
        t = self.A.attach_diff(self.b, self.t, "ak-t1", caption="again", root=repo)   # replaces, no duplicate
        self.assertEqual(t["branch"], "ak-t1")
        self.assertEqual([(a["kind"], a["ref"], a["file"], a["caption"]) for a in t["attachments"]],
                         [("diff", "ak-t1", "", "again")])
        self.assertIn("diff of branch ak-t1", "\n".join(self.A.render(self.b, t)))

    def test_archive_moves_folder_and_show_renders(self):
        self.A.attach(self.b, self.t, [self.file("shot.png")], caption="dark")
        lines = "\n".join(self.A.render(self.b, self.b.get(self.t)))
        self.assertIn("ATTACHMENTS:", lines)
        self.assertIn(str(self.b.dir / "attachments" / self.t / "shot.png"), lines)
        self.b.update(self.t, status="done")
        later = dt.datetime.now().astimezone() + dt.timedelta(days=5)
        self.assertEqual(self.b.archive(at=later), [self.t])
        moved = self.b.archive_dir / "attachments" / self.t / "shot.png"
        self.assertTrue(moved.is_file())
        self.assertFalse((self.b.dir / "attachments" / self.t).exists())
        self.assertEqual(self.A.folder(self.b, self.t), moved.parent)
        self.assertIn(str(moved), "\n".join(self.A.render(self.b, self.b.get(self.t))))


class BoardCliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["AGENTRYKIT_STATE_DIR"] = self.tmp.name

    def tearDown(self):
        os.environ.pop("AGENTRYKIT_STATE_DIR", None)
        self.tmp.cleanup()

    def run_cli(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            rc = main(list(argv))
        return rc, out.getvalue()

    def test_cli_round_trip(self):
        rc, out = self.run_cli("board", "add", "--role", "developer", "--title", "Add /health", "--scope", "200")
        self.assertEqual((rc, out.strip()), (0, B.shown("T-1")))
        self.assertEqual(self.run_cli("board", "set", "T-1", "--status", "review", "--note", "done: abc123")[0], 0)
        rc, out = self.run_cli("board", "show", "T-1", "--json")
        self.assertEqual(json.loads(out)["status"], "review")
        rc, out = self.run_cli("board", "list", "--status", "review")
        self.assertIn("Add /health", out)
        self.assertEqual(self.run_cli("board", "next", "--role", "developer")[0], 1)
        self.assertEqual(self.run_cli("board", "show", "T-99")[0], 2)

    def test_top_level_aliases(self):
        """Init's next step: `ak add "<what to build>"` works, role developer by default."""
        rc, out = self.run_cli("add", "Fix the login page")
        self.assertEqual((rc, out.strip()), (0, B.shown("T-1")))
        rc, out = self.run_cli("show", "T-1", "--json")
        t = json.loads(out)
        self.assertEqual((t["role"], t["title"]), ("developer", "Fix the login page"))
        self.assertEqual(self.run_cli("add", "--role", "reviewer", "--title", "Review T-1")[1].strip(), B.shown("T-2"))
        self.assertEqual(self.run_cli("set", "T-1", "--status", "blocked", "--note", "why")[0], 0)
        self.assertEqual(self.run_cli("requeue", "T-1", "--note", "again")[0], 0)
        rc, out = self.run_cli("take", "T-1")
        self.assertEqual(rc, 0)
        self.assertIn("no agent will be started", out)
        b = B.Board(Path(self.tmp.name))
        self.assertEqual(b.get("T-1")["status"], "in-progress")
        self.assertEqual(self.run_cli("release", "T-1")[0], 0)
        self.assertEqual(b.get("T-1")["status"], "triaged")
        rc, out = self.run_cli("list", "--role", "reviewer")
        self.assertIn("Review T-1", out)
        self.assertNotIn("Fix the login page", out)
        self.assertEqual(self.run_cli("add")[0], 2)                                  # no title
        self.assertEqual(self.run_cli("add", "x", "--title", "y")[0], 2)             # two titles


    def test_cli_requeue_parked_note_says_so(self):
        self.run_cli("add", "x")
        rc, out = self.run_cli("requeue", "T-1", "--note", "parked (waiting on): site publisher")
        self.assertEqual(rc, 2)                                   # a park names what it waits for
        rc, out = self.run_cli("requeue", "T-1", "--note", "site publisher", "--waits-for", "Asha")
        self.assertEqual(rc, 0)
        self.assertIn("[parked] not requeued", out)
        self.assertIn("`ak board set T-1 --status triaged`", out)
        self.assertEqual(B.Board(Path(self.tmp.name)).get("T-1")["status"], "parked")
        rc, out = self.run_cli("requeue", "T-1", "--note", "handover: next step")
        self.assertIn("T-1 [queued] requeued", out)
        self.assertEqual(B.Board(Path(self.tmp.name)).get("T-1")["status"], "triaged")

    def test_requeue_stops_the_old_chat_unless_the_chat_requeues_itself(self):
        """A requeued ticket whose chat lives (stuck at a prompt) was never restarted by dispatch."""
        from unittest import mock
        from agentrykit import launch as L
        self.run_cli("add", "x")
        self.run_cli("board", "set", "T-1", "--status", "in-progress", "--owner", "dev")
        w = {"ticket": "T-1", "pane": "%7", "pid": "1"}
        with mock.patch.object(L, "running_workers", return_value=[w]), \
             mock.patch.object(L, "retire_pane") as rp, mock.patch.object(B, "kit_config", return_value={}):
            with mock.patch.dict(os.environ, {"AGENTRYKIT_TICKET": "T-1"}):
                self.assertEqual(self.run_cli("requeue", "T-1", "--note", "handover")[0], 0)
            rp.assert_not_called()                       # its own handover: it runs `ak retire` next
            self.run_cli("board", "set", "T-1", "--status", "in-progress", "--owner", "dev")
            with mock.patch.dict(os.environ, {"AGENTRYKIT_TICKET": ""}):
                rc, out = self.run_cli("requeue", "T-1")
            self.assertEqual(rc, 0)
            rp.assert_called_once()
            self.assertEqual(rp.call_args[0][1], "%7")
            self.assertIn("stopping its chat (%7)", out)
            rp.side_effect = RuntimeError("tmux gone")
            self.run_cli("board", "set", "T-1", "--status", "in-progress", "--owner", "dev")
            with mock.patch.dict(os.environ, {"AGENTRYKIT_TICKET": ""}):
                rc, out = self.run_cli("requeue", "T-1")
            self.assertEqual(rc, 0)                      # the requeue stands; reap closes the chat later
            self.assertIn("reap closes it", out)
        self.assertEqual(B.Board(Path(self.tmp.name)).get("T-1")["status"], "triaged")

    def test_cli_attach(self):
        self.run_cli("add", "ui")
        shot = Path(self.tmp.name) / "shot.png"
        shot.write_bytes(b"png")
        rc, out = self.run_cli("board", "attach", "T-1", str(shot), "--caption", "light")
        self.assertEqual((rc, out.strip()), (0, "T-1: 1 attachment(s)"))
        rc, out = self.run_cli("board", "show", "T-1")
        self.assertIn("ATTACHMENTS:", out)
        self.assertIn('"light"', out)
        self.assertEqual(self.run_cli("board", "attach", "T-1", str(shot), "--diff", "x")[0], 2)
        self.assertEqual(self.run_cli("board", "attach", "T-1")[0], 2)

if __name__ == "__main__":
    unittest.main()
