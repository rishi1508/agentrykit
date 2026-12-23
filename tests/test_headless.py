"""Headless mode (ak up --headless, no tmux) and talking to a worker (ak attach, blocked question)."""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import attach as A
from agentrykit import board as B
from agentrykit import cockpit as K
from agentrykit import config as C
from agentrykit import dispatch as D
from agentrykit import headless as H
from agentrykit import launch as L
from agentrykit import up as U


def cfg(**over):
    d = C.default_tree()
    d["project"]["name"] = "acme-app"
    return B.normalise(B._merge(d, over))


def quiet():
    s = contextlib.ExitStack()
    out = io.StringIO()
    s.enter_context(contextlib.redirect_stdout(out))
    s.enter_context(contextlib.redirect_stderr(io.StringIO()))
    return s, out


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "acme-app"
        self.root.mkdir()
        self.state = Path(self.tmp.name) / "state"
        env = mock.patch.dict(os.environ, {"AGENTRYKIT_ROOT": str(self.root),
                                           "AGENTRYKIT_STATE_DIR": str(self.state)})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("AGENTRYKIT_HEADLESS", None)
        self.addCleanup(self.tmp.cleanup)
        self.board = B.Board(self.state)
        self.cfg = cfg()

    def record(self, tid, pid, log_lines=()):
        log = H.log_path(self.state, tid)
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("".join(json.dumps(e) + "\n" for e in log_lines))
        H.write_record(self.state, {"ticket": tid, "role": "developer", "account": "", "name": "w", "pid": pid,
                                    "cwd": str(self.root), "log": str(log), "started": B.now()})
        return log


class EnabledTest(Base):
    def test_off_by_default_with_tmux(self):
        with mock.patch("shutil.which", return_value="/usr/bin/tmux"):
            self.assertFalse(H.enabled(self.cfg, self.state))

    def test_each_switch(self):
        with mock.patch("shutil.which", return_value="/usr/bin/tmux"):
            self.assertTrue(H.enabled(cfg(launch={"headless": True}), self.state))
            with mock.patch.dict(os.environ, {"AGENTRYKIT_HEADLESS": "1"}):
                self.assertTrue(H.enabled(self.cfg, self.state))
            H.marker(self.state).parent.mkdir(parents=True)
            H.marker(self.state).write_text("x")
            self.assertTrue(H.enabled(self.cfg, self.state))
        with mock.patch("shutil.which", return_value=None):         # no tmux: always headless
            self.assertTrue(H.enabled(self.cfg, None))

    def test_config_key_documented(self):
        self.assertIn("launch.headless", C.SCHEMA)
        self.assertIs(C.SCHEMA["launch.headless"].default, False)


class StartTest(Base):
    def test_start_detached_writes_record_and_log(self):
        seen = {}

        class P:
            pid = 4242

        def popen(argv, **kw):
            seen.update(argv=argv, **kw)
            return P()

        packet = self.root / "packet.md"
        packet.write_text("do the thing")
        argv = ["claude", "--agent", "x", "--model", "opus", "do the thing"]
        with mock.patch.object(L, "build_command", return_value=(argv, {"PATH": "/bin"})), \
                mock.patch("shutil.which", return_value="/bin/claude"), mock.patch.object(L, "pretrust"):
            pane = H.start(self.root, self.cfg, "developer", ticket="T-1", packet=packet, popen=popen)
        self.assertEqual(pane, "pid:4242")
        self.assertEqual(seen["argv"][:5], ["claude", "-p", "--output-format", "stream-json", "--verbose"])
        self.assertEqual(seen["argv"][-1], "do the thing")
        self.assertTrue(seen["start_new_session"])
        self.assertEqual(seen["env"]["AGENTRYKIT_HEADLESS"], "1")
        rec = H.read_record(self.state, "T-1")
        self.assertEqual((rec["pid"], rec["ticket"]), (4242, "T-1"))
        self.assertTrue(Path(rec["log"]).is_file())

    def test_no_claude_is_a_launch_error(self):
        with mock.patch.object(L, "build_command", return_value=(["claude", "m"], {"PATH": "/x"})), \
                mock.patch("shutil.which", return_value=None):
            with self.assertRaises(L.LaunchError):
                H.start(self.root, self.cfg, "developer", ticket="T-1", popen=lambda *a, **k: None)

    def test_start_worker_routes_by_mode(self):
        with mock.patch.object(H, "enabled", return_value=True), \
                mock.patch.object(H, "start", return_value="pid:1") as hs, \
                mock.patch.object(L, "start_in_cockpit", return_value="%3") as cs:
            self.assertEqual(L.start_worker(self.root, self.cfg, "developer", ticket="T-1"), "pid:1")
        hs.assert_called_once()
        cs.assert_not_called()
        with mock.patch.object(H, "enabled", return_value=False), \
                mock.patch.object(L, "start_in_cockpit", return_value="%3"):
            self.assertEqual(L.start_worker(self.root, self.cfg, "developer", ticket="T-1"), "%3")


class LivenessTest(Base):
    def test_running_and_live_panes_without_tmux(self):
        self.record("T-1", 11)
        self.record("T-2", 12)
        with mock.patch.object(H, "alive", side_effect=lambda pid: str(pid) == "11"), \
                mock.patch.object(L, "panes", return_value=None):
            rows = L.running_workers(self.cfg)
            live = L.live_panes(self.cfg)
        self.assertEqual([(r["ticket"], r["pane"], r["headless"]) for r in rows], [("T-1", "pid:11", True)])
        self.assertEqual(live, {"pid:11"})          # a set, not None: dead headless claims get requeued

    def test_dispatch_requeues_an_ended_run_but_not_a_blocked_one(self):
        t1 = self.board.add("developer", "ended")
        t2 = self.board.add("developer", "asks a question")
        for t, pid in ((t1, "pid:11"), (t2, "pid:12")):
            self.board.claim(t["id"], "w", pane=pid)
        self.board.update(t2["id"], status="blocked", note="Which table, users or members? default: users")
        tickets = self.board.all()
        inp = D.Inputs(queued=[], in_progress=[t for t in tickets if t["status"] == "in-progress"], running=[],
                       cfg=self.cfg, live_panes=set())
        acts = [a for a in D.decide(inp) if a.act == "requeue"]
        self.assertEqual([a.ticket for a in acts], [t1["id"]])

    def test_alive_needs_a_claude_cmdline(self):
        self.assertFalse(H.alive(""))
        self.assertFalse(H.alive("pid"))
        self.assertFalse(H.alive(os.getpid()) and "claude" not in L._cmdline(os.getpid()))


class RenderTest(unittest.TestCase):
    def test_events(self):
        self.assertIn("started (opus, session s-1)",
                      H.render(json.dumps({"type": "system", "subtype": "init", "model": "opus", "session_id": "s-1"})))
        msg = {"type": "assistant", "message": {"content": [
            {"type": "text", "text": "Looking at the board."},
            {"type": "tool_use", "name": "Bash", "input": {"command": "ak board show T-1\nsecond line"}}]}}
        self.assertEqual(H.render(json.dumps(msg)), "Looking at the board.\n  > Bash ak board show T-1")
        self.assertEqual(H.render(json.dumps({"type": "result", "subtype": "success", "total_cost_usd": 0.5})),
                         "· finished: success ($0.50)")
        self.assertIsNone(H.render(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result"}]}})))
        self.assertEqual(H.render("Error: not logged in\n"), "Error: not logged in")

    def test_session_id_and_argv(self):
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "T-1.jsonl"
            log.write_text("junk\n" + json.dumps({"type": "system", "session_id": "abc"}) + "\n")
            self.assertEqual(H.session_id(log), "abc")
            self.assertEqual(H.session_id(Path(d) / "missing"), "")
        self.assertEqual(H.headless_argv(["claude", "--x", "msg"]),
                         ["claude", "-p", "--output-format", "stream-json", "--verbose", "--x", "msg"])


class StatusTest(Base):
    def test_blocked_question_and_mode_line(self):
        t = self.board.add("developer", "Rename the users table")
        self.board.update(t["id"], status="blocked", note="Rename in place\n or copy?  default: copy")
        q = K.blocked_question(self.board.get(t["id"]))
        self.assertEqual(q, "Rename in place or copy? default: copy")
        with mock.patch.object(L, "running_workers", return_value=[]), \
                mock.patch.object(H, "enabled", return_value=True):
            text = K.status(self.root, self.cfg)
        self.assertIn("headless (no tmux)", text)
        sid = B.shown(t["id"], B.ticket_key(self.cfg))
        self.assertIn(f"{sid} Rename the users table\n      ? Rename in place or copy? default: copy", text)
        self.assertIn(f'ak answer {sid} "<your answer>"', text)
        self.assertIn(f"ak attach {sid}", text)
        self.assertNotIn("ak attach T-n", text)

    def test_status_change_notes_are_skipped(self):
        self.assertEqual(K.blocked_question({"notes": [{"text": "the real question"}, {"text": "status blocked"}]}),
                         "the real question")
        self.assertEqual(K.blocked_question({"notes": []}), "")


class AttachTest(Base):
    def attach(self, tid, workers=(), **kw):
        s, out = quiet()
        with s, mock.patch.object(L, "running_workers", return_value=list(workers)):
            rc = A.attach(self.root, self.cfg, tid, **kw)
        return rc, out.getvalue()

    def test_unknown_ticket(self):
        self.assertEqual(self.attach("T-99")[0], 2)

    def test_cockpit_worker_opens_its_window(self):
        t = self.board.add("developer", "x")
        calls = []
        with mock.patch.object(L, "tmux", side_effect=lambda *a, **k: calls.append(a) or ""):
            rc, _ = self.attach(t["id"], [{"ticket": t["id"], "pane": "%5"}], inside_tmux=False,
                                execvp=lambda f, argv: calls.append(("exec", *argv)))
        self.assertEqual(rc, 0)
        self.assertIn(("select-window", "-t", "%5"), calls)
        self.assertEqual(calls[-1], ("exec", "tmux", "-u", "attach", "-t", "=agentrykit-acme-app"))
        with mock.patch.object(L, "tmux", side_effect=lambda *a, **k: calls.append(a) or ""):
            self.attach(t["id"], [{"ticket": t["id"], "pane": "%5"}], inside_tmux=True)
        self.assertEqual(calls[-1], ("switch-client", "-t", "%5"))

    def test_running_headless_worker_is_followed(self):
        t = self.board.add("developer", "x")
        log = self.record(t["id"], 77)
        got = []
        rc, out = self.attach(t["id"], [{"ticket": t["id"], "pane": "pid:77", "pid": "77", "headless": True}],
                              follower=lambda lg, pid: got.append((lg, pid)) or 0)
        self.assertEqual((rc, got), (0, [(log, "77")]))
        self.assertIn("running headless", out)

    def test_ended_blocked_worker_reopens_its_chat(self):
        t = self.board.add("developer", "x")
        self.board.claim(t["id"], "w", pane="pid:77")
        self.board.update(t["id"], status="blocked", note="Copy or move? default: copy")
        self.record(t["id"], 77, [{"type": "system", "subtype": "init", "session_id": "sess-9"}])
        seen = {}
        cwd = os.getcwd()
        self.addCleanup(os.chdir, cwd)
        with mock.patch.object(L, "build_command", return_value=(["claude", "--agent", "a", "-"], {})):
            rc, out = self.attach(t["id"], execvpe=lambda f, argv, env: seen.update(argv=argv, env=env))
        self.assertEqual(rc, 0)
        self.assertEqual(seen["argv"][-2:], ["--resume", "sess-9"])
        self.assertEqual(seen["env"]["AGENTRYKIT_HEADLESS"], "1")
        self.assertIn("? Copy or move? default: copy", out)
        self.assertEqual(self.board.get(t["id"])["claim"]["pane"], f"pid:{os.getpid()}")
        self.assertEqual(H.read_record(self.state, t["id"])["pid"], os.getpid())

    def test_no_chat_says_how_to_answer(self):
        t = self.board.add("developer", "x")
        self.board.update(t["id"], status="blocked", note="Which port? default: 8080")
        rc, out = self.attach(t["id"])
        self.assertEqual(rc, 1)
        self.assertIn("? Which port? default: 8080", out)
        self.assertIn(f'ak answer {t["id"]} "<your answer>"', out)

    def test_follow_prints_then_stops_when_the_worker_ends(self):
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "T-1.jsonl"
            log.write_text(json.dumps({"type": "assistant", "message": {"content": [
                {"type": "text", "text": "hello"}]}}) + "\n")
            out = io.StringIO()
            self.assertEqual(A.follow(log, "1", out=out, poll=0, alive=lambda pid: False), 0)
        self.assertEqual(out.getvalue(), "hello\n· the worker has ended\n")


class UpHeadlessTest(Base):
    def test_up_headless_sets_marker_dispatches_and_follows(self):
        seen = []
        s, out = quiet()
        with s, mock.patch("shutil.which", return_value="/usr/bin/tmux"):
            rc = U.up(headless=True, run=lambda argv: seen.append(argv) or 0, watcher=lambda r, c: "watcher up",
                      follow=lambda: seen.append("follow") or 0)
        self.assertEqual(rc, 0)
        self.assertEqual(seen, [["dispatch"], "follow"])         # no cockpit at all
        self.assertTrue(H.marker(self.state).exists())
        self.assertIn("ak attach T-n", out.getvalue())
        # the marker alone keeps later starts headless, until ak down
        seen.clear()
        with quiet()[0]:
            U.up(no_attach=True, run=lambda argv: seen.append(argv) or 0, watcher=lambda r, c: "w")
        self.assertEqual(seen, [["dispatch"]])
        with quiet()[0]:
            U.down(run=lambda argv: 0, stopper=lambda r: "stopped")
        self.assertFalse(H.marker(self.state).exists())

    def test_no_tmux_means_headless_without_the_flag(self):
        seen = []
        with quiet()[0], mock.patch("shutil.which", return_value=None):
            U.up(no_attach=True, run=lambda argv: seen.append(argv) or 0, watcher=lambda r, c: "w")
        self.assertEqual(seen, [["dispatch"]])
        self.assertFalse(H.marker(self.state).exists())         # not asked for: nothing to clear later

    def test_watch_status_rounds(self):
        out = io.StringIO()
        with mock.patch.object(U, "status", return_value="STATUS"):
            self.assertEqual(U.watch_status(every=0, rounds=2, out=out), 0)
        self.assertEqual(out.getvalue().count("STATUS"), 2)

    def test_cli_flags(self):
        from agentrykit.cli import build_parser
        p = build_parser()
        self.assertTrue(p.parse_args(["up", "--headless"]).headless)
        self.assertEqual(p.parse_args(["status", "--watch", "3"]).watch, 3.0)
        self.assertEqual(p.parse_args(["attach", "T-4"]).ticket, "T-4")


class RetireHeadlessTest(Base):
    def test_no_live_run_refuses(self):
        with mock.patch.dict(os.environ, {"AGENTRYKIT_TICKET": "T-1", "AGENTRYKIT_HEADLESS": "1"}), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(L._retire_headless(0), 2)

    def test_live_run_is_stopped_later(self):
        self.record("T-1", 55)
        with mock.patch.dict(os.environ, {"AGENTRYKIT_TICKET": "T-1"}), \
                mock.patch.object(H, "alive", return_value=True), \
                mock.patch("subprocess.Popen") as po, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(L._retire_headless(3), 0)
        argv = po.call_args[0][0]
        self.assertEqual(argv[:4], [sys.executable, "-m", "agentrykit", "retire"])
        self.assertIn("55", argv)


if __name__ == "__main__":
    unittest.main()
