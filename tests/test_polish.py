"""Small polish fixes, one test (or more) each.

Tested elsewhere:
  `ak stop --all`             tests/test_owner_terminal.py
  board pane redraw on resize tests/test_boardpane*.py (SIGWINCH, size read per draw)
  CSP / generic 500           tests/test_web.py test_the_page_has_a_strict_content_security_policy,
                                     test_an_error_never_echoes_the_exception
"""
import contextlib
import datetime as _dt
import http.client
import io
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import unittest  # noqa: E402

from c_helpers import TempRepo, sh  # noqa: E402
from test_web import TOKEN, WebBase  # noqa: E402

from agentrykit import _ccommon as K  # noqa: E402
from agentrykit import attachments as A  # noqa: E402
from agentrykit import board as B  # noqa: E402
from agentrykit import cli  # noqa: E402
from agentrykit import doctor  # noqa: E402
from agentrykit import home_tick as HT  # noqa: E402
from agentrykit import tokens as TK  # noqa: E402
from agentrykit import util  # noqa: E402
from agentrykit import watcher as W  # noqa: E402
from agentrykit import web  # noqa: E402
from agentrykit import worktree as WT  # noqa: E402

PKG = Path(__file__).resolve().parent.parent


class UmaskTest(unittest.TestCase):
    def _run(self, code):
        with tempfile.TemporaryDirectory() as d:
            return subprocess.run([sys.executable, "-c", code], cwd=d, capture_output=True, text=True,
                                  env={**os.environ, "PYTHONPATH": str(PKG)}, check=True).stdout.strip()

    def test_importing_the_package_leaves_the_umask_alone(self):
        """`import agentrykit` changed the umask of whatever imported it."""
        self.assertEqual(self._run("import os; os.umask(0o002); import agentrykit, agentrykit.util; "
                                   "print(oct(os.umask(0o002)))"), "0o2")

    def test_kit_files_are_never_group_or_world_writable(self):
        code = ("import os; os.umask(0o002); from agentrykit import cli\n"
                "try: cli.main(['config', 'path'])\nexcept BaseException: pass\n"
                "open('f', 'w').close(); print(oct(os.stat('f').st_mode & 0o777))")
        self.assertEqual(self._run(code), "0o644")


class EvidenceHardeningTest(WebBase):
    def setUp(self):
        super().setUp()
        self.b = self.boards["acme-app"]
        self.tid = self.b.add("developer", "with shots")["id"]
        shot = self.d / "shot.png"
        shot.write_bytes(b"\x89PNG fake")
        A.attach(self.b, self.tid, [shot])
        self.k = self.key("acme-app")

    def get(self, path):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", path, headers={"Host": f"127.0.0.1:{self.port}", "X-AK-Token": TOKEN})
        r = c.getresponse()
        r.read()
        c.close()
        return r

    def test_a_symlinked_attachment_folder_is_404(self):
        live = A.folder(self.b, self.tid)
        outside = self.d / "outside"
        outside.mkdir()
        (outside / "shot.png").write_bytes(b"not evidence")
        for f in live.iterdir():
            f.unlink()
        live.rmdir()
        live.symlink_to(outside)
        self.assertEqual(self.get(f"/api/evidence/{self.k}/{self.tid}/shot.png").status, 404)

    def test_a_symlinked_attachment_file_is_404(self):
        f = A.folder(self.b, self.tid) / "shot.png"
        target = self.d / "elsewhere.png"
        target.write_bytes(b"x")
        f.unlink()
        f.symlink_to(target)
        self.assertEqual(self.get(f"/api/evidence/{self.k}/{self.tid}/shot.png").status, 404)

    def test_an_unknown_type_downloads_instead_of_rendering(self):
        (A.folder(self.b, self.tid) / "x.svg").write_text("<svg onload=alert(1)/>")
        t = self.b.get(self.tid)
        t["attachments"].append({"file": "x.svg", "kind": "image", "caption": "", "at": "", "by": "x"})
        self.b._write(t)
        r = self.get(f"/api/evidence/{self.k}/{self.tid}/x.svg")
        self.assertEqual(r.status, 200)
        self.assertEqual(r.getheader("Content-Type"), "application/octet-stream")
        self.assertEqual(r.getheader("Content-Disposition"), "attachment")
        self.assertEqual(self.get(f"/api/evidence/{self.k}/{self.tid}/shot.png").getheader("Content-Type"),
                         "image/png")


class StaleWebPidTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"XDG_STATE_HOME": self.tmp.name})
        self.env.start()
        self.procs = []

    def tearDown(self):
        for p in self.procs:
            p.kill()
            p.wait()
        self.env.stop()
        self.tmp.cleanup()

    def write_info(self, argv):
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", *argv])
        self.procs.append(p)
        web.info_path().parent.mkdir(parents=True, exist_ok=True)
        web.info_path().write_text(json.dumps({"pid": p.pid, "port": 1}))
        return p.pid

    def test_a_reused_pid_is_not_the_page(self):
        pid = self.write_info(["some-other-program"])
        self.assertIsNone(web.running())
        self.assertIsNone(doctor._web_pid(web.info_path()))

    def test_the_real_page_still_counts(self):
        pid = self.write_info(["agentrykit", "home", "web", "--serve"])
        self.assertEqual(web.running()["pid"], pid)
        self.assertEqual(doctor._web_pid(web.info_path()), pid)


class WebStartLockTest(unittest.TestCase):
    def test_start_runs_under_the_start_lock(self):
        held = []

        @contextlib.contextmanager
        def lock(path):
            held.append(Path(path).name)
            yield

        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"XDG_STATE_HOME": d}), \
                mock.patch.object(util, "file_lock", lock), \
                mock.patch.object(web, "_start", side_effect=lambda w, l: held.append("started") or {"pid": 1}):
            web.start()
        self.assertEqual(held, ["web.start.lock", "started"])


class PageWordingTest(unittest.TestCase):
    page = (PKG / "agentrykit" / "templates" / "web_page.html").read_text()

    def test_priority_is_a_word_not_a_code(self):
        self.assertIn('P0: "urgent"', self.page)
        self.assertIn("esc(pri(", self.page)

    def test_diff_button_is_named_by_title_not_branch(self):
        self.assertNotIn("data-name=\"${esc(it.branch", self.page)
        self.assertIn('"The change: " + it.title', self.page)

    def test_empty_projects_line_has_no_command(self):
        self.assertIn("No projects yet. A project shows here once AgentryKit is set up in it.", self.page)


class TickTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"XDG_STATE_HOME": self.tmp.name})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_a_real_pass_holds_the_tick_lock_and_a_dry_run_does_not(self):
        held = []

        @contextlib.contextmanager
        def lock(path):
            held.append(Path(path).name)
            yield

        with mock.patch.object(util, "file_lock", lock), mock.patch.object(HT, "_tick", return_value=[]):
            HT.tick(dry_run=True)
            self.assertEqual(held, [])
            HT.tick()
        self.assertEqual(held, ["tick.lock"])

    def test_a_typed_message_gets_a_delivered_audit_line(self):
        repo = TempRepo()
        try:
            box = HT.home_dir() / "outbox" / "k1"
            box.mkdir(parents=True)
            (box / "assistant").write_text(json.dumps({"by": "main", "text": "hello", "at": "t0"}) + "\n")
            with mock.patch.object(W, "type_message", return_value=""):
                self.assertEqual(HT._deliver_outbox("k1", "assistant", "%3", repo.root), 1)
            lines = (K.state_dir(repo.root) / "logs" / "direct-actions.jsonl").read_text().splitlines()
            e = json.loads(lines[-1])
            self.assertEqual((e["verb"], e["args"], e["after"]), ("say-delivered", ["assistant", "hello"],
                                                                  {"delivered": "typed", "where": "%3"}))
        finally:
            repo.cleanup()


class HousekeepTest(unittest.TestCase):   # TEAM-15
    def setUp(self):
        self.repo = TempRepo()
        self.b = B.Board(B.kit_state_dir(self.repo.root))
        tid = self.b.add("developer", "old")["id"]
        t = self.b.get(tid)
        t["status"] = "done"
        t["done_at"] = (_dt.datetime.now().astimezone() - _dt.timedelta(days=60)).isoformat()
        self.b._write(t)
        self.tid = tid

    def tearDown(self):
        self.repo.cleanup()

    def test_archives_old_done_tickets_then_waits_an_hour(self):
        did = W.housekeep(self.repo.root, {}, at=1000.0)
        self.assertIn(f"archived {self.tid}", did)
        self.assertNotIn(self.tid, [t["id"] for t in self.b.all()])
        t2 = self.b.add("developer", "x")["id"]
        t = self.b.get(t2)
        t["status"], t["done_at"] = "done", "2020-01-01T00:00:00+00:00"
        self.b._write(t)
        self.assertEqual(W.housekeep(self.repo.root, {}, at=1000.0 + 60), [])
        self.assertIn(f"archived {t2}", W.housekeep(self.repo.root, {}, at=1000.0 + W.HOUSEKEEP_EVERY_SEC))

    def test_a_non_git_project_skips_the_worktree_prune(self):
        import shutil
        shutil.rmtree(self.repo.root / ".git")
        with mock.patch("agentrykit.worktree.prune", side_effect=AssertionError("pruned")):
            self.assertIn(f"archived {self.tid}", W.housekeep(self.repo.root, {}, at=1000.0))

    def test_off_when_configured(self):
        self.assertEqual(W.housekeep(self.repo.root, {"watch": {"housekeeping": False}}, at=1.0), [])
        self.assertIn(self.tid, [t["id"] for t in self.b.all()])


class ReportTest(unittest.TestCase):   # TEAM-18
    def test_cycle_time_and_failure_rate(self):
        repo = TempRepo()
        try:
            now = _dt.datetime.now().astimezone()
            iso = lambda d: (now - d).isoformat()  # noqa: E731
            tickets = [
                {"id": "T-1", "status": "done", "created": iso(_dt.timedelta(hours=5)), "done_at": iso(_dt.timedelta(hours=3))},
                {"id": "T-2", "status": "done", "created": iso(_dt.timedelta(hours=10)), "done_at": iso(_dt.timedelta(hours=4))},
                {"id": "T-3", "status": "done", "created": iso(_dt.timedelta(days=30)), "done_at": iso(_dt.timedelta(days=20))},
                {"id": "T-4", "status": "new", "created": iso(_dt.timedelta(hours=1)),
                 "notes": [{"by": "dispatch", "at": iso(_dt.timedelta(minutes=5)),
                            "text": "requeued: launch failed: no tmux"}]},
            ]
            for kind in ("merged", "merged", "gate_failed", "conflict"):
                K.log_event(repo.root, kind)
            with tempfile.TemporaryDirectory() as d:
                r = TK.report(repo.root, {}, "7d", dirs=[Path(d)], tickets=tickets)
            self.assertEqual(r["done"], 2)
            self.assertEqual(r["cycle_hours_median"], 4.0)
            self.assertEqual((r["merge_tries"], r["merge_failures"], r["merge_failure_rate"]), (4, 2, 0.5))
            self.assertEqual(r["failures_by_kind"], {"gate_failed": 1, "conflict": 1})
            self.assertEqual(r["dead_starts"], 1)
            self.assertIn("2 of 4 merge tries failed (50%)", TK.format_report(r))
        finally:
            repo.cleanup()


class HelpTest(unittest.TestCase):
    def test_help_is_grouped_and_agent_commands_share_one_line(self):
        h = cli.build_parser().format_help()
        for title in ("Start and stop:", "Tickets:", "Merge and review:", "Set up:"):
            self.assertIn(title, h)
        self.assertIn("Run by the agents themselves", h)
        self.assertNotRegex(h, r"(?m)^  dispatch ")
        self.assertIn("ak <command> --help", h)

    def test_no_press_s_outside_the_board_pane(self):
        self.assertNotIn("Change anything: press s", (PKG / "agentrykit" / "cli.py").read_text())


class QuietSetupTest(unittest.TestCase):
    def test_setup_output_goes_to_a_log(self):
        repo = TempRepo('[commands]\nworktree_setup = "echo noisy-setup-output"\n')
        try:
            tid = B.Board(B.kit_state_dir(repo.root)).add("developer", "x")["id"]
            with mock.patch("agentrykit.trust.allowed", return_value=True):
                WT.new(repo.root, tid)
            log = K.state_dir(repo.root) / "logs" / f"wt-setup-{tid}.log"
            self.assertIn("noisy-setup-output", log.read_text())
        finally:
            repo.cleanup()


class BoardWordsTest(unittest.TestCase):
    def setUp(self):
        self.repo = TempRepo()
        self.cwd = os.getcwd()
        os.chdir(self.repo.root)

    def tearDown(self):
        os.chdir(self.cwd)
        self.repo.cleanup()

    def run_ak(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = cli.main(list(argv))
            except SystemExit as e:
                rc = e.code
        return rc, out.getvalue(), err.getvalue()

    def test_empty_board_says_what_to_do(self):
        self.assertIn('No tickets yet. Add one: ak add "what to do"', self.run_ak("list")[1])

    def test_only_finished_tickets_says_they_are_hidden(self):
        b = B.Board(B.kit_state_dir(self.repo.root))
        tid = b.add("developer", "x")["id"]
        b.update(tid, status="done")
        self.assertIn("Finished ones are hidden: ak list --all", self.run_ak("list")[1])

    def test_an_add_error_names_ak_add(self):
        rc, _, err = self.run_ak("add", "--role", "no-such-role", "x")
        self.assertNotEqual(rc, 0)
        self.assertIn("ak add:", err)

    def test_new_shows_as_queued(self):
        B.Board(B.kit_state_dir(self.repo.root)).add("developer", "waiting one")
        out = self.run_ak("list")[1]
        self.assertIn("queued", out)
        self.assertNotRegex(out, r"\bnew\b")


class WorktreeTicketTest(unittest.TestCase):   # wt rows
    def setUp(self):
        self.repo = TempRepo()

    def tearDown(self):
        self.repo.cleanup()

    def test_new_and_rm_refuse_a_ticket_not_on_the_board(self):
        with self.assertRaises(WT.GitError):
            WT._known_ticket(self.repo.root, "T-999")
        self.assertEqual(WT._known_ticket(self.repo.root, "feature/x"), "feature/x")
        tid = B.Board(B.kit_state_dir(self.repo.root)).add("developer", "x")["id"]
        self.assertEqual(WT._known_ticket(self.repo.root, tid), tid)

    def test_a_fresh_branch_is_fresh_not_merged(self):
        tid = B.Board(B.kit_state_dir(self.repo.root)).add("developer", "x")["id"]
        p = WT.new(self.repo.root, tid, setup=False)
        br = sh("git rev-parse --abbrev-ref HEAD", p)
        self.assertFalse(WT.has_own_commits(self.repo.root, br))
        self.repo.commit_on(p, "f.txt", "x")
        self.assertTrue(WT.has_own_commits(self.repo.root, br))


class EscapesInTicketTextTest(unittest.TestCase):
    """Titles lost their terminal escapes already; scope, details, notes and checkpoints did not, and the
    board pane and `ak show` print them."""
    BAD = "ok\x1b[2Jline\x1b]0;pwned\x07\nsecond\x07 line\x00"

    def test_scope_details_notes_and_checkpoints_are_plain_text(self):
        r = TempRepo()
        self.addCleanup(r.cleanup)
        board = B.Board(B.kit_state_dir(r.root))
        t = board.add("developer", "t", scope=self.BAD, details=self.BAD)
        board.update(t["id"], note=self.BAD, checkpoint=self.BAD)
        board.update(t["id"], scope=self.BAD, details=self.BAD)
        got = board.get(t["id"])
        blob = json.dumps([got["scope"], got["details"], got["checkpoint"], [n["text"] for n in got["notes"]]])
        self.assertNotIn("\\u001b", blob)
        self.assertNotIn("\\u0007", blob)
        self.assertNotIn("\\u0000", blob)
        self.assertEqual(got["scope"], "okline\nsecond line", "escapes and control bytes go, the line break stays")
        self.assertEqual(got["details"], "okline\nsecond line")
        self.assertEqual(got["checkpoint"]["text"] if isinstance(got["checkpoint"], dict) else got["checkpoint"],
                         "okline\nsecond line")


class TextWidthTest(unittest.TestCase):
    def test_devanagari_vowel_signs_take_no_column(self):
        from agentrykit import term
        self.assertEqual(term.width("हिन्दी"), 3)             # ह न द; the signs sit on their letters
        self.assertEqual(term.width("日本"), 4)

    def test_a_piped_list_cuts_long_titles_with_an_ellipsis(self):
        from agentrykit import term
        t = {"id": "T-1", "status": "queued", "priority": "P1", "role": "developer", "title": "word " * 30}
        line = B.render_list([t])
        self.assertTrue(line.endswith("…"), line)
        self.assertLessEqual(term.width(line.split("  ")[-1]), 70)

    def test_a_list_cut_to_a_width_keeps_its_columns(self):
        ts = [{"id": "T-1", "status": "queued", "priority": "P1", "role": "developer", "title": "short"},
              {"id": "T-22", "status": "in-progress", "priority": "P1", "role": "developer", "title": "x\ny"}]
        first, second = B.render_list(ts, width=80).splitlines()
        self.assertEqual(first.index("short"), second.index("x y"), "titles start in the same column")
        self.assertIn("T-1   queued", first)

    def test_the_settings_hint_is_cut_with_an_ellipsis_in_columns(self):
        from agentrykit import settings as S
        drawn = []
        scr = mock.Mock()
        scr.getmaxyx.return_value = (10, 20)
        scr.addnstr.side_effect = lambda y, x, text, n, attr=0: drawn.append(text)
        screen = object.__new__(S.Screen)
        screen.scr, screen.c = scr, mock.Mock(error=Exception)
        screen.put(0, 0, "a long help line that cannot fit")
        screen.put(1, 0, "हिन्दी हिन्दी हिन्दी हिन्दी हिन्दी हिन्दी हिन्दी हिन्दी")
        self.assertTrue(all(x.endswith("…") for x in drawn), drawn)
        self.assertTrue(all(__import__("agentrykit.term", fromlist=["x"]).width(x) <= 19 for x in drawn), drawn)

    def test_the_pane_detail_shows_local_times_not_raw_iso(self):
        from agentrykit import boardpane as BP
        t = {"id": "T-1", "title": "x", "role": "developer", "status": "queued", "priority": "P1",
             "created": "2026-11-12T09:52:39+05:30", "updated": "2026-11-12T09:52:39+05:30",
             "notes": [{"at": "2026-11-12T09:53:00+05:30", "by": "dev", "text": "hello"}]}
        text = "\n".join(BP.detail(t, width=80, height=30))
        self.assertNotIn("2026-11-12T", text)
        self.assertIn("hello", text)


class PaneInputTest(unittest.TestCase):
    def test_pasted_or_repeated_keys_are_all_kept(self):
        from agentrykit import boardpane as BP
        self.assertEqual(BP.split_keys("jjj"), ["j", "j", "j"])
        self.assertEqual(BP.split_keys("\x1b[B\x1b[Bj"), ["\x1b[B", "\x1b[B", "j"])
        self.assertEqual(BP.split_keys("\x1b"), ["\x1b"])
        self.assertEqual(BP.split_keys("j\x1b"), ["j", "\x1b"])
        self.assertEqual(BP.split_keys("\x1b[1;5Aq"), ["\x1b[1;5A", "q"])

    def test_the_reader_hands_them_out_one_at_a_time(self):
        import os as _os
        from agentrykit import boardpane as BP
        r, w = _os.pipe()
        wr, ww = _os.pipe()                      # the resize wake-up pipe, separate from the keys
        self.addCleanup(lambda: [_os.close(x) for x in (r, w, wr, ww)])
        keys = object.__new__(BP._Keys)          # not __init__: it asks pytest's captured stdin for a descriptor
        keys.fd, keys.wake, keys._pending = r, (wr, ww), []
        _os.write(w, b"jjk")
        self.assertEqual([keys.read(0.2) for _ in range(3)], ["j", "j", "k"])

    def test_a_dumb_terminal_gets_plain_rows_not_cursor_escapes(self):
        from agentrykit import boardpane as BP
        out = io.StringIO()
        out.isatty = lambda: True
        with mock.patch.dict(os.environ, {"TERM": "dumb"}), mock.patch("sys.stdin.isatty", return_value=True), \
                mock.patch.object(BP.time, "sleep", side_effect=KeyboardInterrupt):
            BP.run(lambda: [], 1, out=out)
        self.assertNotIn("\x1b", out.getvalue())


class InitWordingTest(unittest.TestCase):
    def test_summary_says_what_the_owner_name_is_for(self):
        src = (PKG / "agentrykit" / "init_wizard.py").read_text()
        self.assertIn('prompts call you', src)
        self.assertNotIn("owner {g('project.owner') or '(not set)'}", src)


class ReadmeGapsTest(unittest.TestCase):
    def test_readme_says_what_it_does_not_do(self):
        r = (PKG / "README.md").read_text()
        self.assertIn("## What it does not do (yet)", r)
        for word in ("Linear", "Jira", "recurring"):
            self.assertIn(word, r)


if __name__ == "__main__":
    unittest.main()
