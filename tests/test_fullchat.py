"""A worker chat that ended with its context full is saved, stopped and its ticket requeued for a fresh chat."""
import datetime as dt
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_direct_actions import DirectBase  # noqa: E402

from agentrykit import fullchat as F  # noqa: E402
from agentrykit import home_tick as HT  # noqa: E402
from agentrykit import launch as L  # noqa: E402
from agentrykit import projects as PJ  # noqa: E402
from agentrykit import registry as R  # noqa: E402
from agentrykit import share as S  # noqa: E402
from agentrykit import watcher as W  # noqa: E402

STOP = F._stop
T0 = dt.datetime(2030, 1, 2, 10, 0).astimezone()
WORDS = "Autocompact is thrashing: the context refilled to the limit within 3 turns of the previous compact"


def usage(n):
    return {"input_tokens": 3, "cache_read_input_tokens": n - 3, "cache_creation_input_tokens": 0}


class Base(DirectBase):
    def setUp(self):
        super().setUp()
        F._seen.clear()
        F._measured.clear()
        for k, v in (("user.name", "a"), ("user.email", "a@example.invalid")):
            self.git(self.root, "config", k, v)
        (self.root / ".gitignore").write_text("*.secret\n")
        self.git(self.root, "add", ".gitignore")
        self.git(self.root, "commit", "-qm", "base")
        self.tid = self.board.add(title="Big one", role="developer")["id"]
        self.wt = self.d / "wt"
        self.git(self.root, "worktree", "add", "-q", "-b", f"agentrykit/{self.tid}", str(self.wt))
        self.state = self.board.dir.parent
        self.claim()
        self.kill = self.patch(F, "_stop")
        self.patch(L, "panes", return_value=[{"pane": "%7", "pid": "4242", "ticket": self.tid, "role": "developer",
                                              "account": "", "name": "dev", "window": "w"}])
        self.pid = self.patch(F, "_pid", return_value=4242)
        self.say = self.patch(W, "say")

    def patch(self, obj, name, **kw):
        p = mock.patch.object(obj, name, **kw)
        self.addCleanup(p.stop)
        return p.start()

    def git(self, cwd, *args):
        return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()

    def claim(self):
        self.board.claim(self.tid, "dev")
        with self.board.lock():
            t = self.board.get(self.tid)
            t["claim"]["pane"] = "%7"
            self.board._write(t)
        sid = S.chat_id(self.state, f"developer:{self.tid}")
        self.f = S.transcript(Path(os.environ["CLAUDE_CONFIG_DIR"]), self.wt, sid)
        self.f.parent.mkdir(parents=True, exist_ok=True)
        self.f.write_text("")

    def rec(self, o, sec=0):
        with self.f.open("a") as fh:
            fh.write(json.dumps({**o, "timestamp": (T0 + dt.timedelta(seconds=sec)).isoformat()}) + "\n")

    def reply(self, text="ok", sec=0, tokens=40_000):
        self.rec({"type": "assistant", "message": {"content": [{"type": "text", "text": text}], "usage": usage(tokens)}}, sec)

    def prompt(self, text, sec=0):
        self.rec({"type": "user", "message": {"role": "user", "content": text}}, sec)

    def error(self, sec=0):
        self.rec({"type": "assistant", "apiError": F.ERROR, "isApiErrorMessage": True,
                  "message": {"model": "<synthetic>", "content": [{"type": "text", "text": WORDS}], "usage": usage(3)}}, sec)
        with self.f.open("a") as fh:           # Claude Code writes its bookkeeping after it
            fh.write('{"type": "last-prompt"}\n{"type": "mode"}\n')

    def tick(self, sec=90):
        return F.tick(T0 + dt.timedelta(seconds=sec))

    def ticket(self):
        return self.board.get(self.tid)

    def left_alone(self):
        self.kill.assert_not_called()
        self.assertEqual(self.ticket()["status"], "in-progress")


class DetectTest(Base):
    def test_the_words_in_a_text_or_a_tool_result_are_not_the_error(self):
        self.prompt(WORDS)
        self.rec({"type": "user", "message": {"content": [{"type": "tool_result", "content": json.dumps({"apiError": F.ERROR})}]}})
        self.reply(f"It said: {WORDS}, apiError {F.ERROR}")
        self.assertEqual(self.tick(), [])
        self.left_alone()

    def test_another_api_error_is_left_to_others(self):
        self.rec({"type": "assistant", "apiError": "overloaded", "isApiErrorMessage": True, "message": {"content": []}})
        self.assertEqual(self.tick(), [])
        self.left_alone()

    def test_a_chat_that_went_on_is_alive(self):
        self.error()
        self.prompt("carry on", 5)
        self.assertEqual(self.tick(), [])
        self.reply("on it", 8)
        self.assertEqual(self.tick(), [])
        self.left_alone()

    def test_it_waits_a_minute(self):
        self.error()
        self.assertEqual(self.tick(30), [])
        self.left_alone()
        self.assertEqual(len(self.tick(61)), 1)

    def test_a_ticket_whose_merge_is_at_the_gate_is_left_alone(self):
        from agentrykit import slots
        self.error()
        self.patch(slots, "status", return_value={"gate": {"holders": [{"label": f"merge {self.tid}"}], "waiting": []}})
        self.assertEqual(self.tick(), [])
        self.left_alone()

    def test_a_ticket_no_longer_in_progress_is_left_alone(self):
        self.error()
        self.board.update(self.tid, status="review")
        self.assertEqual(self.tick(), [])
        self.kill.assert_not_called()


class ClearTest(Base):
    def test_work_is_saved_on_the_branch_and_the_ticket_requeued(self):
        (self.wt / "a.py").write_text("x = 1\n")
        (self.wt / "key.secret").write_text("no\n")
        (self.root / "owner.txt").write_text("the owner's own\n")
        self.board.update(self.tid, checkpoint="half the form is done")
        main = self.git(self.root, "rev-parse", "main")
        self.error()
        did = self.tick()
        self.assertEqual(len(did), 1, did)
        self.kill.assert_called_once_with(self.root, self.state, 4242, self.tid)
        t = self.ticket()
        self.assertEqual((t["status"], t["owner"], t[F.FIELD]), ("triaged", "", 1))
        self.assertIn("a.py", t["notes"][-1]["text"])
        self.assertIn("half the form is done", t["notes"][-1]["text"])
        self.assertEqual(self.git(self.wt, "show", "--name-only", "--format=", "HEAD"), "a.py")
        self.assertEqual(self.git(self.wt, "status", "--porcelain"), "")
        self.assertEqual(self.git(self.root, "rev-parse", "main"), main)                 # the main checkout: untouched
        self.assertEqual(self.git(self.root, "status", "--porcelain"), "?? .agentrykit/\n?? owner.txt")
        self.say.assert_not_called()
        self.assertEqual(self.tick(), [])                                                # once

    def test_nothing_uncommitted_makes_no_commit(self):
        head = self.git(self.wt, "rev-parse", "HEAD")
        self.error()
        self.tick()
        self.assertEqual(self.git(self.wt, "rev-parse", "HEAD"), head)
        self.assertIn("no uncommitted work", self.ticket()["notes"][-1]["text"])

    def test_another_branch_or_a_merge_under_way_is_not_committed(self):
        (self.wt / "a.py").write_text("x = 1\n")
        (Path(self.git(self.wt, "rev-parse", "--absolute-git-dir")) / "MERGE_HEAD").write_text("0" * 40 + "\n")
        self.assertIn("under way", F.save_work(self.root, self.wt, self.tid))
        self.assertIn("not on the ticket's branch", F.save_work(self.root, self.wt, "T-99"))
        self.assertIn("no worktree", F.save_work(self.root, self.root, self.tid))
        self.assertEqual(self.git(self.wt, "status", "--porcelain"), "?? a.py")

    def test_a_refused_commit_leaves_the_work_and_says_so(self):
        (self.wt / "a.py").write_text("x = 1\n")
        hook = Path(self.git(self.root, "rev-parse", "--absolute-git-dir")) / "hooks" / "pre-commit"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\necho no secrets please >&2\nexit 1\n")
        hook.chmod(0o755)
        self.assertIn("no secrets please", F.save_work(self.root, self.wt, self.tid))
        self.assertTrue((self.wt / "a.py").is_file())

    def test_a_chat_that_wakes_while_its_work_is_saved_is_not_stopped(self):
        self.error()

        def wake(*_):
            self.prompt("carry on", 80)
            return "saved"
        self.patch(F, "save_work", side_effect=wake)
        self.assertEqual(self.tick(), [])
        self.left_alone()

    def test_another_process_in_the_pane_is_not_stopped(self):
        self.error()
        self.pid.side_effect = [4242, 5151]
        self.assertEqual(self.tick(), [])
        self.left_alone()

    def test_the_second_time_the_ticket_goes_to_the_lead(self):
        self.error()
        self.tick()
        self.kill.reset_mock()
        S.new_chat(self.state, f"developer:{self.tid}")
        self.claim()
        self.error(200)
        did = self.tick(300)
        self.assertIn("second time", did[0])
        self.kill.assert_called_once()
        t = self.ticket()
        self.assertEqual((t["status"], t[F.FIELD]), ("blocked", 0))
        self.assertIn("no new chat was started", t["notes"][-1]["text"])
        self.say.assert_called_once()

    def test_the_ticker_runs_it_and_survives_its_failure(self):
        with mock.patch.object(R, "load", return_value=[]), mock.patch.object(F, "tick", side_effect=ValueError("x")) as m:
            did = HT._tick(T0)
        m.assert_called_once()
        self.assertTrue(any("full context: failed: ValueError" in x for x in did), did)


class StopTest(Base):
    def test_only_that_process_is_ended_and_the_queue_started(self):
        with mock.patch.object(F.os, "kill") as kill, mock.patch.object(F.subprocess, "Popen") as popen:
            STOP(self.root, self.state, 4242, self.tid)
        kill.assert_called_once_with(4242, 15)
        self.assertIn("4242", popen.call_args.args[0])
        self.assertEqual(popen.call_args.kwargs["cwd"], self.root)


class FreshChatTest(Base):
    def args(self, moved):
        return S.session_args(self.state, {}, "developer", self.tid, self.wt, dict(os.environ), moved)

    def test_the_next_chat_is_fresh_even_after_a_typed_message(self):
        self.reply()
        self.assertEqual(self.args([])[0], "--resume")
        self.error(5)
        self.prompt("write a checkpoint", 9)
        moved, old = [], self.f.stem
        flag, sid = self.args(moved)
        self.assertEqual(flag, "--session-id")
        self.assertNotEqual(sid, old)
        self.assertEqual(moved, [str(self.f)])
        self.assertEqual(S.chat_id(self.state, f"developer:{self.tid}"), sid)

    def test_a_chat_that_recovered_is_resumed(self):
        self.error()
        self.prompt("carry on", 5)
        self.reply("done", 9)
        self.assertEqual(self.args([])[0], "--resume")


class StartLoadTest(Base):
    def told(self):
        return [m["text"] for m in PJ.outbox("_main").get("main", [])]

    def test_over_half_the_limit_is_said_once(self):
        self.reply(tokens=81_000)
        self.assertEqual(len(self.tick()), 1)
        self.assertIn("81k tokens", self.told()[0])
        F._measured.clear()
        F._seen.clear()
        self.assertEqual(self.tick(), [])
        self.assertEqual(len(self.told()), 1)
        d = json.loads((HT.home_dir() / "start-load.json").read_text())[R.load()[0].key]["developer"]
        self.assertEqual((d["tokens"], d["limit_k"]), (81_000, 150))

    def test_a_normal_start_is_only_recorded(self):
        self.reply(tokens=44_000)
        self.assertEqual(self.tick(), [])
        self.assertEqual(self.told(), [])

    def again(self, sec):
        F._measured.clear()
        F._seen.clear()
        return self.tick(sec)

    def brief(self, sec):
        f = self.root / ".agentrykit" / "roles" / "developer.md"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("short")
        at = (T0 + dt.timedelta(seconds=sec)).timestamp()
        os.utime(f, (at, at))

    def test_a_chat_from_before_the_brief_changed_does_not_count(self):
        self.reply(tokens=81_000)
        self.brief(60)
        self.assertEqual(self.tick(), [])
        self.assertNotIn("tokens", F._load()[R.load()[0].key]["developer"])
        self.f.write_text("")
        self.reply(tokens=81_000, sec=120)          # a new one does
        self.assertEqual(len(self.again(200)), 1)

    def test_still_too_full_after_a_change_is_said_again(self):
        self.reply(tokens=81_000)
        self.assertEqual(len(self.tick()), 1)
        self.brief(60)
        self.f.write_text("")
        self.reply(tokens=80_000, sec=120)
        self.assertEqual(len(self.again(200)), 1)
        self.assertEqual(self.again(260), [])

    def test_changed_settings_count_and_a_rewritten_config_does_not(self):
        key, cfg = "k", {"launch": {}, "roles": {"developer": {"autocompact": "150k", "account": "a"}}}
        F.note_settings(key, cfg, T0)
        self.assertNotIn("changed", F._load()[key]["developer"])
        cfg["roles"]["developer"]["account"] = "b"
        F.note_settings(key, cfg, T0)
        self.assertNotIn("changed", F._load()[key]["developer"])
        cfg["launch"]["worker_plugins_off"] = ["x@y"]
        F.note_settings(key, cfg, T0)
        self.reply(tokens=81_000, sec=-60)
        self.assertEqual(F.start_load(key, "P", cfg, "developer", self.f, self.root), "")


del Base, DirectBase
