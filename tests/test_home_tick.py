"""The machine ticker: should_start / is_idle on snapshots with fake clocks, and
a two-project tick against a fake tmux with a fake claude behind it (tests/fake_tmux.py)."""
import datetime as _dt
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_registry import Base  # noqa: E402

import unittest  # noqa: E402

from agentrykit import board as B  # noqa: E402
from agentrykit import capacity as CAP  # noqa: E402
from agentrykit import home_tick as HT  # noqa: E402
from agentrykit import projects as PJ  # noqa: E402
from agentrykit import registry as R  # noqa: E402
from agentrykit import watcher as W  # noqa: E402

T0 = _dt.datetime(2026, 11, 11, 20, 0, tzinfo=_dt.timezone.utc)


def at(minutes: float = 0, seconds: float = 0) -> _dt.datetime:
    return T0 + _dt.timedelta(minutes=minutes, seconds=seconds)


def snap(**kw) -> dict:
    s = {"key": "acme-app", "name": "acme-app", "chat": True, "top_pane": None, "paused": False, "missing": False,
         "queued": 0, "outbox": 0, "workers": 0, "attention": [], "transcript_bytes": 100, "top_board_at": "",
         "idle_close_min": 20, "allot": 0}
    s.update(kw)
    return s


class WatcherDownTest(unittest.TestCase):
    def test_only_a_project_that_is_up_and_not_stopped(self):
        self.assertTrue(HT.watcher_down(snap(top_pane="%1", watcher=False)))
        self.assertTrue(HT.watcher_down(snap(workers=2, watcher=False)))
        self.assertFalse(HT.watcher_down(snap(top_pane="%1", watcher=True)))
        self.assertFalse(HT.watcher_down(snap(watcher=False)), "nothing runs: `ak down` left it off")
        self.assertFalse(HT.watcher_down(snap(top_pane="%1", watcher=False, stopped=True)), "`ak stop` holds")
        self.assertFalse(HT.watcher_down(snap(top_pane="%1", watcher=False, missing=True)))


class ShouldStartTest(unittest.TestCase):
    def test_a_waiting_message_starts_it_without_slots_but_not_when_stopped(self):
        self.assertIn("1 message", HT.should_start(snap(outbox=1), 0, {}))
        self.assertEqual(HT.should_start(snap(outbox=1, paused=True, stopped=True), 0, {}), "")   # waits for `ak resume`

    def test_a_pause_holds_the_work_but_not_a_message_or_a_timer(self):
        self.assertIn("1 message", HT.should_start(snap(outbox=1, paused=True), 0, {}))
        self.assertEqual(HT.should_start(snap(outbox=1, outbox_fyi=1, paused=True), 0, {}), "")
        self.assertEqual(HT.should_start(snap(attention=["T-2"], paused=True), 0, {"attention": []}), "")

    def test_queued_work_starts_it_only_with_an_allotment(self):
        self.assertIn("2 queued", HT.should_start(snap(queued=2), 1, {}))
        self.assertEqual(HT.should_start(snap(queued=2), 0, {}), "")
        self.assertEqual(HT.should_start(snap(queued=2, paused=True), 3, {}), "")

    def test_a_ticket_newly_blocked_or_in_review_starts_it_once(self):
        prev = {"attention": ["T-1"]}
        self.assertIn("T-2 needs a look", HT.should_start(snap(attention=["T-1", "T-2"]), 0, prev))
        self.assertEqual(HT.should_start(snap(attention=["T-1"]), 0, prev), "")
        # first sight of a project is a baseline, not a change: no start storm when the ticker first runs
        self.assertEqual(HT.should_start(snap(attention=["T-1"]), 0, None), "")

    def test_never_when_running_missing_or_without_a_top_chat(self):
        for s in (snap(outbox=1, top_pane="%1"), snap(outbox=1, missing=True), snap(outbox=1, chat=False)):
            self.assertEqual(HT.should_start(s, 4, {}), "")


class IsIdleTest(unittest.TestCase):
    def prev(self, active_min: float, **kw) -> dict:
        p = {"running": True, "active_at": at(active_min).isoformat(), "transcript_bytes": 100, "top_board_at": ""}
        p.update(kw)
        return p

    def test_idle_after_the_configured_minutes_of_nothing(self):
        s = snap(top_pane="%1")
        self.assertFalse(HT.is_idle(s, self.prev(0), at(19, 59)))
        self.assertTrue(HT.is_idle(s, self.prev(0), at(20)))
        self.assertTrue(HT.is_idle(snap(top_pane="%1", idle_close_min=5), self.prev(0), at(5)))

    def test_any_sign_of_life_resets_the_clock(self):
        p = self.prev(0)
        for s in (snap(top_pane="%1", transcript_bytes=101), snap(top_pane="%1", top_board_at="2026-11-11T20:10"),
                  snap(top_pane="%1", outbox=1), snap(top_pane="%1", workers=1),
                  snap(top_pane="%1", queued=1, allot=1)):
            self.assertFalse(HT.is_idle(s, p, at(30)), s)
            self.assertEqual(HT.active_at(s, p, at(30)), at(30))
        # queued work it has no slots for keeps nobody awake
        self.assertTrue(HT.is_idle(snap(top_pane="%1", queued=1, allot=0), p, at(30)))

    def test_a_chat_just_seen_running_starts_a_fresh_clock(self):
        s = snap(top_pane="%1")
        self.assertFalse(HT.is_idle(s, None, at(99)))
        self.assertFalse(HT.is_idle(s, self.prev(0, running=False), at(99)))

    def test_zero_means_never_and_a_stopped_chat_is_never_idle(self):
        self.assertFalse(HT.is_idle(snap(top_pane="%1", idle_close_min=0), self.prev(0), at(999)))
        self.assertFalse(HT.is_idle(snap(), self.prev(0), at(999)))


CONFIG = '[project]\nname = "{name}"\n\n[roles.assistant]\n\n[roles.developer]\n'


class TwoProjectTickTest(Base):
    """`tick` over two registered projects, with tmux and claude faked on PATH."""

    def setUp(self):
        super().setUp()
        bin_dir = self.d / "bin"
        bin_dir.mkdir()
        tmux = bin_dir / "tmux"
        tmux.write_text(f"#!/bin/sh\nexec {sys.executable} {Path(__file__).resolve().parent / 'fake_tmux.py'} \"$@\"\n")
        tmux.chmod(tmux.stat().st_mode | stat.S_IEXEC)
        self.tmux_state = self.d / "tmux.json"
        self.p_env = mock.patch.dict(os.environ, {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                                                  "FAKE_TMUX_STATE": str(self.tmux_state), "TMUX": ""})
        self.p_env.start()
        self.watchers = []
        self.p_watch = mock.patch.object(W, "start", side_effect=lambda root: self.watchers.append(root.name) or "ok")
        self.p_watch.start()
        self.dead = set()      # projects whose watcher died; the others report a live pid
        self.p_wpid = mock.patch.object(W, "running_pid", side_effect=lambda root: None if root.name in self.dead else 4242)
        self.p_wpid.start()
        self.roots = {}
        for name, prio in (("alpha", "high"), ("beta", "low")):
            root = self.repo(name)
            (root / ".agentrykit").mkdir()
            (root / ".agentrykit" / "config.toml").write_text(CONFIG.format(name=name))
            R.ensure(root, priority=prio)
            self.roots[name] = root
        with R.path().open("a") as fh:
            fh.write('\n[home]\nassistant_name = "Asha"\nmax_chats = 4\ndigest_hour = -1\n')   # the digest: test_digest

    def tearDown(self):
        self.p_wpid.stop()
        self.p_watch.stop()
        self.p_env.stop()
        super().tearDown()

    def board(self, name: str) -> B.Board:
        return B.Board(B.kit_state_dir(self.roots[name]))

    def sess(self, name: str) -> str:
        return "agentrykit-" + R.resolve(name).key

    def chat(self, name: str, **flags) -> None:
        """Change what the fake shows on a project's top chat screen (draft="..", busy=True, mode=True)."""
        st = json.loads(self.tmux_state.read_text())
        for w in st["sessions"][self.sess(name)]["windows"]:
            for p in w["panes"]:
                if p.get("claude"):
                    p.update(flags)
        self.tmux_state.write_text(json.dumps(st))

    def windows(self) -> dict:
        st = json.loads(self.tmux_state.read_text()) if self.tmux_state.exists() else {"sessions": {}}
        return {s: [w["name"] for w in v["windows"]] for s, v in st["sessions"].items()}

    def typed(self, session: str) -> list[str]:
        st = json.loads(self.tmux_state.read_text())
        return [t for w in st["sessions"][session]["windows"] for p in w["panes"] for t in p.get("typed", [])]

    def test_start_deliver_idle_close_and_restart(self):
        t1 = self.board("alpha").add("developer", "build the thing")["id"]
        with mock.patch.object(W, "lead_pane", return_value=None):
            self.assertEqual(PJ.say("beta", None, "please look at the release"), "queued")

        # pass 1: alpha starts for its queued work, beta for its waiting message; files written
        did = HT.tick(at(0))
        self.assertTrue(any("alpha: start alpha's Assistant (1 queued" in d for d in did), did)
        self.assertTrue(any("beta: start beta's Assistant (1 message" in d for d in did), did)
        self.assertEqual(self.windows(), {self.sess("alpha"): ["home", "status", "developer"], self.sess("beta"): ["home", "status", "developer"]})
        self.assertEqual(sorted(self.watchers), ["alpha", "beta"])
        ov = json.loads((HT.home_dir() / "overview.json").read_text())
        self.assertEqual([(r["name"], r["queued"], r["allot"], r["top_running"]) for r in ov["projects"]],
                         [("alpha", 1, 1, True), ("beta", 0, 0, True)])
        self.assertEqual((ov["gates"]["running"], ov["gates"]["waiting"]), ([], []))   # the machine gate queue
        alpha = R.resolve("alpha").key
        self.assertEqual(CAP.read_allot(alpha, at(1)), 1)
        self.assertIsNone(CAP.read_allot(alpha, at(6)))           # stale after 5 min: dispatch ignores it
        self.assertEqual(self.typed(self.sess("beta")), [])      # just started: the message waits a pass

        # pass 2: the waiting message is typed into beta's chat (the fake claude answers) and cleared
        did = HT.tick(at(0, 30))
        self.assertIn("beta: typed 1 waiting message(s) into beta's Assistant", did)
        self.assertEqual(self.typed(self.sess("beta")), ["[Asha (main)] please look at the release"])
        self.assertEqual(PJ.outbox(R.resolve("beta").key), {})
        self.assertEqual(HT.tick(at(1)), [])                      # nothing new: nothing done

        # alpha's work is finished elsewhere; 20 min of nothing later both chats get /exit ...
        self.board("alpha").update(t1, status="done", by="someone")
        self.assertEqual(HT.tick(at(20, 50)), [])                 # beta answered at 0:30, alpha had queued work at 1:00
        did = HT.tick(at(21, 1))
        self.assertEqual(sorted(d.split(":")[0] for d in did if "sent /exit" in d), ["alpha", "beta"], did)
        log = json.loads(self.tmux_state.read_text())["log"]
        self.assertEqual(sum(1 for a in log if a[0] == "send-keys" and "/exit" in a), 2)   # one each, by pane id
        self.assertEqual(self.windows(), {self.sess("alpha"): ["home", "status", "developer"], self.sess("beta"): ["home", "status", "developer"]})
        # ... and a pass >= 10 s later closes each window by id (the board pane outlived /exit)
        self.assertEqual(HT.tick(at(21, 5)), [])
        did = HT.tick(at(21, 12))
        self.assertEqual(sorted(d for d in did if "closed" in d),
                         ["alpha: closed alpha's Assistant (idle)", "beta: closed beta's Assistant (idle)"])
        self.assertEqual(self.windows(), {})
        self.assertEqual(HT.tick(at(22)), [])                     # closed stays closed

        # a ticket going blocked brings alpha's chat back (it reads the board on start)
        self.board("alpha").update(t1, status="blocked", note="which db?", by="dev")
        did = HT.tick(at(23))
        self.assertTrue(any(f"alpha: start alpha's Assistant ({t1} needs a look" in d for d in did), did)
        self.assertEqual(self.windows(), {self.sess("alpha"): ["home", "status", "developer"]})
        log = (HT.home_dir() / "tick.log").read_text()
        self.assertIn("closed beta's Assistant (idle)", log)

    def test_a_message_stuck_over_2_min_tells_apex_once(self):
        """A project message that could not be typed
        for 2 minutes is said to Home's main chat once, never left to wait silently; a delivered one never is."""
        from agentrykit import home as H
        with mock.patch.object(W, "lead_pane", return_value=None):
            PJ.say("beta", None, "please look at the release")
        beta = R.resolve("beta").key
        f = HT.home_dir() / "outbox" / beta / "assistant"
        f.write_text(json.dumps({"at": HT._iso(at(0)), "by": "Asha (main)", "text": "please look at the release"}) + "\n")
        told = []
        with mock.patch.object(H, "say", side_effect=lambda text, source=None: told.append(text) or "typed"):
            HT.tick(at(0))                                        # beta starts
            self.chat("beta", draft="half a thought")             # its input line is never empty
            for t in (at(0, 30), at(1), at(1, 59)):
                self.assertFalse(any("stuck" in d for d in HT.tick(t)))
            did = HT.tick(at(2, 30))
            self.assertTrue(any("beta: told the main chat 1 message(s) stuck" in d for d in did), did)
            HT.tick(at(3))
            HT.tick(at(10))
        self.assertEqual(len(told), 1, told)
        self.assertIn("beta", told[0])
        self.assertIn("2 min", told[0])
        self.assertIn(str(f), told[0])

    def note(self, name: str, minutes: float, text: str = "for your next start", **kw) -> None:
        f = HT.home_dir() / "outbox" / R.resolve(name).key / "assistant"
        f.parent.mkdir(parents=True, exist_ok=True)
        with f.open("a") as fh:
            fh.write(json.dumps({"at": HT._iso(at(minutes)), "by": "Asha (main)", "text": text, **kw}) + "\n")

    def test_a_note_waits_for_the_next_start(self):
        from agentrykit import home as H
        with mock.patch.object(W, "lead_pane", return_value=None):
            self.assertEqual(PJ.say("beta", None, "good to know", fyi=True), "queued")
        [m] = PJ.outbox(R.resolve("beta").key)["assistant"]
        self.assertTrue(m["fyi"])
        self.note("beta", 0, fyi=True)
        with mock.patch.object(H, "say") as told:
            self.assertEqual(HT.tick(at(0)) + HT.tick(at(30)), [])      # no start, and no word to Home that it waits
        told.assert_not_called()
        self.note("beta", 31, "please look at the release")
        did = HT.tick(at(31))
        self.assertTrue(any("beta: start beta's Assistant (1 message(s) waiting)" in d for d in did), did)
        self.chat("beta")
        self.assertIn("beta: typed 3 waiting message(s) into beta's Assistant", HT.tick(at(32)))

    def test_a_project_closed_on_purpose_stays_closed_until_there_is_something_new(self):
        from agentrykit import up as U
        t1 = self.board("alpha").add("developer", "build the thing")["id"]
        state = B.kit_state_dir(self.roots["alpha"])
        later = (B.parse_time(B.now()) + _dt.timedelta(seconds=2)).isoformat()
        U._closed_file(state).write_text(later + "\n")                     # `ak down`, after the ticket
        self.assertEqual(HT.tick(at(0)) + HT.tick(at(5)), [])
        self.assertEqual(HT.snapshot(R.resolve("alpha"))["queued"], 0)     # and it holds no slot
        U._closed_file(state).write_text("2020-01-01T00:00:00+00:00\n")    # the ticket is newer than the close
        did = HT.tick(at(6))
        self.assertTrue(any("alpha: start alpha's Assistant (1 queued" in d for d in did), did)
        self.assertIsNone(U.closed_at(state), "a start ends it")
        self.assertTrue(t1)

    def test_a_dead_watcher_of_a_running_project_is_restarted(self):
        self.board("alpha").add("developer", "build the thing")
        HT.tick(at(0))                                            # alpha's chat starts (with its watcher)
        self.watchers.clear()
        self.dead = {"alpha", "beta"}                             # both watchers die; beta was never up
        did = HT.tick(at(0, 30))
        self.assertIn("alpha: restarted its watcher (it had stopped)", did)
        self.assertEqual(self.watchers, ["alpha"], "beta is not running: its watcher stays down")
        self.assertEqual(HT.tick(at(1), dry_run=True), ["alpha: restarted its watcher (it had stopped)"])
        self.assertEqual(self.watchers, ["alpha"], "dry run starts nothing")
        R.set_paused("alpha", True, stopped=True)                 # `ak stop`: the watcher stays down
        self.assertNotIn("alpha: restarted its watcher (it had stopped)", HT.tick(at(1, 30)))
        self.assertEqual(self.watchers, ["alpha"])

    def test_home_idle_close_min_from_the_settings_screen_is_used(self):
        # `[home] idle_close_min` did nothing. It is the machine default now; a project's
        # own `lead.idle_close_min` still wins.
        R.set_home("idle_close_min", "7")
        self.assertEqual(HT.snapshot(R.resolve("alpha"))["idle_close_min"], 7)
        cfg = self.roots["beta"] / ".agentrykit" / "config.toml"
        cfg.write_text(cfg.read_text() + "\n[lead]\nidle_close_min = 3\n")
        self.assertEqual(HT.snapshot(R.resolve("beta"))["idle_close_min"], 3)

    def test_old_chats_are_only_measured_for_a_chat_that_can_be_closed_for_being_idle(self):
        with mock.patch.object(HT, "_transcript_bytes", return_value=5) as measured, \
                mock.patch.object(HT, "_close_min", return_value=0) as close, \
                mock.patch.object(W, "lead_pane", return_value=None):
            self.assertEqual(HT.snapshot(R.resolve("alpha"))["transcript_bytes"], 0)      # no open chat
            W.lead_pane.return_value = "%1"
            self.assertEqual(HT.snapshot(R.resolve("alpha"))["transcript_bytes"], 0)      # never closed
            measured.assert_not_called()
            close.return_value = 7
            self.assertEqual(HT.snapshot(R.resolve("alpha"))["transcript_bytes"], 5)

    def test_exit_is_never_typed_over_a_draft_into_a_running_turn_or_in_copy_mode(self):
        t1 = self.board("alpha").add("developer", "x")["id"]
        HT.tick(at(0))
        self.board("alpha").update(t1, status="done", by="someone")
        HT.tick(at(1))
        for m, flags in ((22, {"draft": "tell me about T-1"}), (23, {"draft": "", "busy": True}),
                         (24, {"busy": False, "mode": True})):
            self.chat("alpha", **flags)
            self.assertEqual([d for d in HT.tick(at(m)) if "/exit" in d], [], flags)
        self.assertEqual([t for t in self.typed(self.sess("alpha")) if "/exit" in t], [])
        self.assertEqual(self.windows(), {self.sess("alpha"): ["home", "status", "developer"]})
        self.chat("alpha", mode=False)                              # the person is done: now it closes
        self.assertTrue([d for d in HT.tick(at(25)) if "sent /exit" in d])

    def test_a_chat_whose_background_command_still_runs_stays_open(self):
        t1 = self.board("alpha").add("developer", "x")["id"]
        HT.tick(at(0))
        self.board("alpha").update(t1, status="done", by="someone")
        HT.tick(at(1))
        with mock.patch.object(HT, "_background", return_value=True):
            self.assertEqual([d for d in HT.tick(at(30)) if "stays open: a background command" in d],
                             ["alpha: alpha's Assistant is idle but stays open: a background command of its own still runs"])
            self.assertEqual(HT.tick(at(31)), [])                   # said once
        self.assertTrue([d for d in HT.tick(at(32)) if "sent /exit" in d])

    def test_a_background_command_is_a_shell_under_the_chat_and_its_servers_are_none(self):
        def look(*kids):
            code = ("import subprocess, sys, time\nks = [subprocess.Popen(['/bin/sh', '-c', k], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL) for k in sys.argv[1:]]\n"
                    "print('up', flush=True)\nsys.stdin.read()\n[k.kill() for k in ks]\n[k.wait() for k in ks]")
            chat = subprocess.Popen([sys.executable, "-c", code, *kids], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            try:
                chat.stdout.readline()
                real = subprocess.run
                with mock.patch("agentrykit.reap._chat_pids", lambda pid, host: [pid]), mock.patch.object(
                        HT.subprocess, "run", lambda a, **k: subprocess.CompletedProcess(a, 0, f"{chat.pid}\n", "")
                        if a[0] == "tmux" else real(a, **k)):
                    return HT._background("%1")
            finally:
                chat.communicate()
        server, watch = "read x", "true /home/x/.claude/shell-snapshots/snapshot-bash-1.sh; read x"
        self.assertFalse(look())
        self.assertFalse(look(server))
        self.assertTrue(look(server, watch))

    def test_a_working_chat_is_not_closed_and_dry_run_changes_nothing(self):
        self.board("alpha").add("developer", "x")
        HT.tick(at(0))
        root = self.roots["alpha"]
        from agentrykit import tokens as T
        tx = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects" / T.slug(root) / "s.jsonl"
        tx.parent.mkdir(parents=True, exist_ok=True)
        for m in range(1, 40, 5):                 # the chat keeps writing: never idle
            with tx.open("a") as fh:
                fh.write("{}\n")
            for t in self.board("alpha").queued():
                self.board("alpha").update(t["id"], status="done", by="x")
            self.assertFalse([d for d in HT.tick(at(m)) if "/exit" in d])
        before = (self.windows(), (HT.home_dir() / "tick-state.json").read_text())
        did = HT.tick(at(90), dry_run=True)
        self.assertTrue(any("sent /exit" in d for d in did), did)
        self.assertEqual((self.windows(), (HT.home_dir() / "tick-state.json").read_text()), before)
        log = json.loads(self.tmux_state.read_text())["log"]
        self.assertFalse([a for a in log if a[0] == "send-keys" and "/exit" in a])

    def test_paused_project_gets_no_slots_and_a_missing_one_is_listed_only(self):
        R.set_paused("alpha", True)
        self.board("alpha").add("developer", "x")
        os.remove(self.roots["beta"] / ".agentrykit" / "config.toml")
        self.assertEqual(HT.tick(at(0)), [])
        ov = json.loads((HT.home_dir() / "overview.json").read_text())
        self.assertEqual([(r["name"], r.get("allot"), r["missing"]) for r in ov["projects"]],
                         [("alpha", 0, False), ("beta", None, True)])
        self.assertEqual(self.windows(), {})

    def test_a_pause_for_a_usage_window_ends_with_it_and_only_that_one(self):
        end = at(60).isoformat()
        def tick(m, resets, pct=5.0):
            wins = (CAP.Window("five_hour", pct, resets),) if resets is not None else (CAP.Window("week", 50.0, ""),)
            with mock.patch.object(HT, "_usage", return_value=CAP.Usage(windows=wins)):
                return HT.tick(at(m))
        def paused():
            return [p.paused for p in R.load()]
        R.pause_for_window("alpha", end)
        R.set_paused("beta", True)                                  # a person's
        self.assertEqual(R.pause_for_window("beta", end).pause_window, "", "theirs stays theirs")
        tick(30, end, 88.0)
        tick(61, at(60, 40).isoformat(), 88.0)                      # an old reading, the time a little off
        with mock.patch.object(HT, "_usage", return_value=None):
            HT.tick(at(62))
        self.assertEqual(paused(), [True, True])
        self.assertTrue(any("resumed" in d for d in tick(63, at(360).isoformat())))
        self.assertEqual(paused(), [False, True])
        R.pause_for_window("alpha", end)
        R.set_paused("alpha", True)                                 # a person pauses it again on top: theirs now
        tick(64, at(360).isoformat())
        self.assertEqual(paused(), [True, True])
        R.set_paused("alpha", False)
        R.pause_for_window("alpha", end)
        R.set_paused("alpha", True, stopped=True)                   # `ak stop`
        tick(65, at(360).isoformat())
        self.assertTrue(R.resolve("alpha").stopped)
        R.set_paused("alpha", False)
        R.pause_for_window("alpha", end)
        tick(50, None)
        self.assertTrue(R.resolve("alpha").paused)
        tick(66, None)                                              # the new window is untouched: no reset time yet
        self.assertFalse(R.resolve("alpha").paused)

    def test_cli_pause_until_window(self):
        u = CAP.Usage(windows=(CAP.Window("five_hour", 85.0, at(60).isoformat()),))
        with mock.patch.object(HT, "usage_now", return_value=u):
            self.assertIn("goes on by itself", self.ak("projects", "pause", "alpha", "--until-window")[1])
        self.assertEqual(R.resolve("alpha").pause_window, at(60).isoformat())
        with mock.patch.object(HT, "usage_now", return_value=None):
            self.assertNotEqual(self.ak("projects", "pause", "beta", "--until-window")[0], 0)
        self.assertFalse(R.resolve("beta").paused)

    def test_cli_once_and_status(self):
        rc, out, _ = self.ak("home", "tick", "--once")
        self.assertEqual((rc, out.strip()), (0, "nothing to do"))
        rc, out, _ = self.ak("home", "tick", "status")
        self.assertEqual(rc, 0)
        self.assertIn("machine ticker not running", out)
        self.assertIn("alpha: high · queued 0", out)


    def test_ensure_running_is_idempotent_and_stop_ends_it(self):
        with mock.patch.dict(os.environ, {"PYTHONPATH": str(Path(__file__).resolve().parent.parent)}):
            first = HT.ensure_running()
            try:
                self.assertIn("started the machine ticker", first)
                self.assertIn("already running", HT.ensure_running())
            finally:
                self.assertIn("stopped the machine ticker", HT.stop())
        self.assertIsNone(HT.running_pid())
        self.assertEqual(HT.stop(), "machine ticker not running")

    def test_start_drops_the_callers_project_and_worker_env(self):
        seen = {}

        class FakeProc:
            pid, returncode = 4242, 0

            def poll(self):
                return 0

        def fake_popen(cmd, **kw):
            seen.update(kw["env"])
            return FakeProc()

        HT.home_dir().mkdir(parents=True, exist_ok=True)
        caller = {k: "from-a-worker" for k in HT.CALLER_ENV}
        with mock.patch.dict(os.environ, dict(caller, KEEP_ME="yes")), \
                mock.patch.object(HT.subprocess, "Popen", fake_popen), \
                mock.patch.object(HT, "running_pid", return_value=None):
            HT.start(wait_sec=0.2)
        self.assertEqual([k for k in HT.CALLER_ENV if k in seen], [])
        self.assertEqual(seen.get("KEEP_ME"), "yes")
        for k in ("AGENTRYKIT_STATE_DIR", "AGENTRYKIT_ROLE", "AGENTRYKIT_NAME", "AGENTRYKIT_ACCOUNT",
                  "AGENTRYKIT_TICKET", "AGENTRYKIT_ROOT"):
            self.assertIn(k, HT.CALLER_ENV)


class HomeStallAlarmTest(Base):
    """Home's own queue stuck (a dialog on the main chat refuses every key) DMs the owner once."""

    def setUp(self):
        super().setUp()
        from agentrykit import home as H
        from agentrykit import chatpane as CP
        self.q = HT.home_dir() / "outbox" / H.OUTBOX_KEY / H.OUTBOX_ROLE
        self.box = HT.home_dir() / "slack-outbox"
        self.box.mkdir(parents=True, mode=0o700)
        p = mock.patch.object(CP, "home_pane", return_value={"pane": "%9", "pid": 1, "dead": False, "cmd": "claude"})
        c = mock.patch.object(W, "_capture", return_value=(
            "Which port should the site use?\n❯ 1. Keep it\n  2. Move it\nEnter to confirm · Esc to cancel\n"))
        p.start(), c.start()
        self.addCleanup(p.stop), self.addCleanup(c.stop)

    def queue(self, *ats: _dt.datetime, why: str = "an unsent draft is on its input line"):
        self.q.parent.mkdir(parents=True, exist_ok=True)
        self.q.write_text("".join(json.dumps({"at": HT._iso(t), "by": "sam", "text": "hi", "why": why}) + "\n"
                                  for t in ats))

    def dms(self) -> list[dict]:
        return [json.loads(f.read_text()) for f in sorted(self.box.glob("*.json"))]

    def test_once_past_the_limit_with_the_listener_schema(self):
        self.queue(at(0), at(1))
        self.assertEqual(HT._home_stall_alarm(at(14)), "")
        self.assertEqual(self.dms(), [])
        self.assertIn("asked the owner", HT._home_stall_alarm(at(16)))
        self.assertEqual(HT._home_stall_alarm(at(30)), "")              # once per oldest message
        [dm] = self.dms()
        self.assertEqual(set(dm), {"id", "kind", "text"})
        self.assertEqual(dm["kind"], "owner_note")
        self.assertRegex(dm["id"], r"^[A-Za-z0-9_.-]{1,64}$")
        self.assertIn("waiting for your answer", dm["text"])             # what to do, not what waits
        self.assertNotIn("port", dm["text"])

    def test_a_new_oldest_message_alarms_again(self):
        self.queue(at(0))
        HT._home_stall_alarm(at(16))
        self.queue(at(20))
        self.assertEqual(HT._home_stall_alarm(at(30)), "")
        self.assertIn("asked the owner", HT._home_stall_alarm(at(36)))
        self.assertEqual(len(self.dms()), 2)

    def test_the_senders_running_chats_hear_it_once(self):
        """"queued" was the last a sender knew. A sender that is no project, or whose chat is stopped, is left."""
        from agentrykit import board as B
        from agentrykit import projects as PJ
        self.queue(at(0), at(1))
        proj = mock.Mock(root=self.d)
        with mock.patch.object(PJ, "_project", return_value=proj), mock.patch.object(B, "kit_config", return_value={}), \
                mock.patch.object(PJ, "_live_targets", return_value=["%5"]) as live, mock.patch.object(PJ, "say") as say:
            HT._home_stall_alarm(at(16))
            HT._home_stall_alarm(at(16 + 600))                          # a reminder: the owner only
            self.assertEqual(say.call_count, 1)
            self.assertEqual(say.call_args.args[0], "sam")
            self.assertIn("2 message(s) from you to Home have waited 16 min", say.call_args.args[2])
            live.return_value = []
            self.queue(at(700))
            HT._home_stall_alarm(at(720))
            self.assertEqual(say.call_count, 1)                         # not started for this

    def test_a_draft_that_stays_for_days_is_asked_about_twice(self):
        """At 15 min and once more two hours later, in plain words; nothing is typed over the draft."""
        draft = "\n" + "─" * 40 + "\n> the owner's half-typed note\n" + "─" * 40 + "\n"
        self.queue(at(0))
        sent = []
        with mock.patch.object(HT, "awake", lambda a, b: b - a), mock.patch.object(W, "_capture", return_value=draft):
            for m in range(0, 43 * 60):
                if HT._home_stall_alarm(at(m)):
                    sent.append(m)
        self.assertEqual(sent, [15, 135])
        for dm in self.dms():
            self.assertIn("never sent", dm["text"])
            self.assertNotIn("half-typed", dm["text"])
            self.assertNotIn("hi", dm["text"].split())
        self.queue(at(9000))
        with mock.patch.object(R, "home_value", side_effect=lambda k: {"stall_alarm_min": 15}.get(k, 0)), \
                mock.patch.object(HT, "awake", lambda a, b: b - a):
            self.assertIn("asked", HT._home_stall_alarm(at(9015)))
            self.assertEqual(HT._home_stall_alarm(at(9900)), "")      # stall_realert_min 0: once only

    def test_no_slack_outbox_logs_only(self):
        self.box.rmdir()
        self.queue(at(0))
        self.assertIn("no slack-outbox", HT._home_stall_alarm(at(16)))
        self.assertFalse(self.box.exists())

    def test_zero_never_and_an_empty_queue_says_nothing(self):
        self.assertEqual(HT._home_stall_alarm(at(60)), "")
        self.queue(at(0))
        with mock.patch.object(R, "home_value", return_value=0):
            self.assertEqual(HT._home_stall_alarm(at(60)), "")
        self.assertEqual(self.dms(), [])


class DraftHoldsTheLineTest(Base):
    """An unsent draft is never typed over, and a message counts as delivered only once it was typed: until then it
    waits, however long (messages sent another way were dropped by Claude Code and logged as delivered)."""

    def setUp(self):
        super().setUp()
        self.now = at(0)
        self.line = "an unsent draft is on its input line"        # what watcher.type_message says
        self.typed: list[str] = []
        for p in (mock.patch.object(HT, "_now", lambda: self.now),
                  mock.patch.object(HT, "awake", lambda a, b: b - a),
                  mock.patch.object(W, "type_message", side_effect=self.type_message)):
            p.start()
            self.addCleanup(p.stop)

    def type_message(self, pane, text, cfg=None, pending=False):
        if not self.line:
            self.typed.append(text)
        return self.line

    def queue(self, key, role, *texts):
        q = HT.home_dir() / "outbox" / key / role
        q.parent.mkdir(parents=True, exist_ok=True)
        q.write_text("".join(json.dumps({"at": HT._iso(self.now), "by": "sam", "text": t}) + "\n" for t in texts))
        return q

    def test_messages_wait_out_a_long_draft_then_all_go_in(self):
        from agentrykit import home as H
        logged = []
        q = self.queue(H.OUTBOX_KEY, H.OUTBOX_ROLE, "shop: drop it?", "dm #4")
        with mock.patch.object(H, "log_say", side_effect=logged.append):
            for _ in range(180):
                self.assertEqual(HT._deliver_outbox(H.OUTBOX_KEY, H.OUTBOX_ROLE, "%47"), 0)
                self.now += _dt.timedelta(minutes=1)
            self.assertEqual(len(q.read_text().splitlines()), 2)
            self.assertEqual([e["verb"] for e in logged], ["say-not-sent"])       # nothing claims a delivery
            self.line = ""                                                       # the draft is gone
            self.assertEqual(HT._deliver_outbox(H.OUTBOX_KEY, H.OUTBOX_ROLE, "%47"), 2)
        self.assertEqual(self.typed, ["[sam] shop: drop it?", "[sam] dm #4"])
        self.assertFalse(q.exists())
        self.assertEqual([e["after"]["delivered"] for e in logged if e["verb"] == "say-delivered"], ["typed", "typed"])

    def test_a_chat_relaunched_mid_delivery_gets_the_message_typed_again(self):
        """A message typed into a chat that was then relaunched (a rename's restart) is
        pending; the new chat's empty line must not read as "sent by hand". Pending is tied to the pane and process
        it was typed into: a different one types it again; the same one still gets Enter-only."""
        seen = []
        def tm(pane, text, cfg=None, pending=False):
            seen.append(pending)
            return W.LEFT if len(seen) == 1 else ""
        q = self.queue("acme-app", "lead", "a")
        with mock.patch.object(W, "type_message", side_effect=tm), \
                mock.patch.object(W, "pane_ident", side_effect=["%47 100", "%47 100", "%47 100", "%52 200"]):
            HT._deliver_outbox("acme-app", "lead", "%47")              # LEFT: pending in "%47 100"
            self.assertEqual(json.loads(q.read_text())["pending_in"], "%47 100")
            seen.clear()
            with mock.patch.object(W, "type_message", side_effect=lambda *a, **k: seen.append(k["pending"]) or W.LEFT):
                HT._deliver_outbox("acme-app", "lead", "%47")          # same chat: still pending (Enter only)
            self.assertEqual(seen, [True])
            HT._deliver_outbox("acme-app", "lead", "%52")              # relaunched: typed afresh, not "sent"
        self.assertEqual(seen[-1], False)
        self.assertFalse(q.exists())


class RegisterHomeTest(unittest.TestCase):
    def test_verbs_join_an_existing_home_group_without_a_clash(self):
        import argparse
        root = argparse.ArgumentParser()
        sub = root.add_subparsers(dest="cmd")
        hs = sub.add_parser("home").add_subparsers(dest="home_cmd")   # what home.py / web.py build
        hs.add_parser("down")
        HT.register_home(hs)
        a = root.parse_args(["home", "tick", "--once"])
        self.assertEqual((a.action, a.once, a.func), ("run", True, HT._cmd))
        self.assertEqual(root.parse_args(["home", "tick", "stop"]).action, "stop")
        self.assertEqual(root.parse_args(["home", "unit"]).action, "unit")


if __name__ == "__main__":
    unittest.main()

