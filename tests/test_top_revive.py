"""The top chat comes back in place (same tab, left of the board, same chat) after Ctrl+Z, kill -STOP or
kill -9, and `ak cockpit up` repairs a half-broken layout. Pure plan cases plus a real private tmux server."""
import os
import shutil
import signal
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from agentrykit import board as B
from agentrykit import cockpit as C
from agentrykit import launch as L


def cfg(**over):
    from agentrykit import config as CF
    d = CF.default_tree()
    return B.normalise(B._merge(d, over))


BOARD = " ".join(C.BOARD_PANE[:3])


def pane(wid, pid, cmd, *, name="assistant", dead="0", role="", ticket=""):
    return {"window_name": name, "window_id": wid, "pane_id": pid, "pane_pid": "1", "pane_dead": dead,
            "pane_start_command": cmd, "pane_current_command": "claude", "role": role, "ticket": ticket}


CHAT = "python -m agentrykit launch assistant --here --name Ada"


class TopPlanTest(unittest.TestCase):
    def test_chat_beside_board_is_ok(self):
        p = C.top_plan([pane("@1", "%1", CHAT), pane("@1", "%2", BOARD)], "assistant")
        self.assertEqual((p["do"], p["dead"], p["extra"]), ("ok", [], []))

    def test_no_chat_starts_beside_board(self):
        p = C.top_plan([pane("@1", "%2", BOARD)], "assistant")
        self.assertEqual((p["do"], p["board"]), ("start", "%2"))

    def test_dead_chat_is_cleared_and_restarted(self):
        p = C.top_plan([pane("@1", "%1", CHAT, dead="1"), pane("@1", "%2", BOARD)], "assistant")
        self.assertEqual((p["do"], p["dead"]), ("start", ["%1"]))

    def test_chat_in_a_stray_window_of_the_same_name_is_joined(self):
        # `ak launch assistant` by hand opened a second window also named "assistant"
        p = C.top_plan([pane("@1", "%2", BOARD), pane("@3", "%5", CHAT, role="assistant")], "assistant")
        self.assertEqual((p["do"], p["pane"], p["board"]), ("join", "%5", "%2"))

    def test_a_second_live_chat_is_extra(self):
        p = C.top_plan([pane("@1", "%1", CHAT), pane("@1", "%2", BOARD), pane("@4", "%7", CHAT)], "assistant")
        self.assertEqual((p["do"], p["extra"]), ("ok", ["%7"]))

    def test_idle_close_and_missing_board_are_left_alone(self):
        closing = pane("@1", "%2", BOARD)
        closing["closing"] = True
        self.assertEqual(C.top_plan([closing], "assistant")["do"], "none")
        self.assertEqual(C.top_plan([], "assistant")["do"], "none")

    def test_workers_and_board_are_never_the_top_chat(self):
        self.assertFalse(C.is_top_chat(pane("@2", "%3", CHAT, ticket="T-1"), "assistant"))
        self.assertFalse(C.is_top_chat(pane("@1", "%2", BOARD), "assistant"))
        self.assertTrue(C.is_top_chat(pane("@1", "%1", "x", role="assistant"), "assistant"))


class PaletteEntryTest(unittest.TestCase):
    def test_restart_assistant_is_in_the_palette(self):
        from agentrykit import boardpane as BP
        e = next(e for e in BP.BUILTIN if e.name == "top.restart")
        self.assertEqual(e.title, "Restart Assistant")


class CtrlZGuardTest(unittest.TestCase):
    def test_ctrl_z_on_a_chat_only_shows_a_hint(self):
        from agentrykit import cockpitbar as CB
        z = CB._ours()["C-z"]
        self.assertIn("#{m:*claude*,#{pane_current_command}}", z)
        self.assertIn("Ctrl+Z is off for chats here", z)
        self.assertTrue(z.endswith('"send-keys C-z"'))     # anything that is not a chat still gets C-z


@unittest.skipUnless(shutil.which("tmux"), "needs tmux")
class TopReviveTmuxTest(unittest.TestCase):
    """A real cockpit on a private tmux server with a fake `claude` (the process is named claude-sleep)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.root, self.state, self.bin = base / "repo", base / "state", base / "bin"
        for d in (self.root, self.state, self.bin, base / "tmux"):
            d.mkdir()
        g = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-C", str(self.root)]
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.root)], check=True)
        (self.root / "README").write_text("x\n")
        subprocess.run(g + ["add", "README"], check=True)
        subprocess.run(g + ["commit", "-qm", "init"], check=True)
        shutil.copy(shutil.which("sleep"), self.bin / "claude-sleep")
        fake = self.bin / "claude"
        # with state/suspend present the fake sits on Claude Code's own Ctrl+Z screen until it gets SIGCONT
        fake.write_text("#!/bin/sh\necho \"$@\" >> \"$AGENTRYKIT_STATE_DIR/argv.txt\"\n"
                        "if [ -e \"$AGENTRYKIT_STATE_DIR/suspend\" ]; then\n"
                        "  trap 'echo cont >> \"$AGENTRYKIT_STATE_DIR/woke\"; rm -f \"$AGENTRYKIT_STATE_DIR/suspend\"' CONT\n"
                        "  printf '\\nClaude Code has been suspended. Run `fg` to bring Claude Code back.\\n'\n"
                        "  while [ -e \"$AGENTRYKIT_STATE_DIR/suspend\" ]; do sleep 60 & wait $!; done\nfi\n"
                        "exec \"$(dirname \"$0\")/claude-sleep\" 60\n")
        fake.chmod(0o755)
        account = base / "acc"   # every chat needs a login; the pane's `ak launch` reads it here
        account.mkdir()
        (self.root / ".agentrykit").mkdir()
        (self.root / ".agentrykit" / "config.toml").write_text(f'[claude]\nconfig_dir = "{account}"\n')
        self.saved = {k: os.environ.get(k) for k in ("TMUX", "TMUX_TMPDIR", "PATH", "AGENTRYKIT_STATE_DIR",
                                                       "AGENTRYKIT_ROOT", "TMUX_PANE")}
        os.environ.pop("TMUX", None)
        os.environ.pop("TMUX_PANE", None)
        os.environ.update(TMUX_TMPDIR=str(base / "tmux"), PATH=f"{self.bin}{os.pathsep}{os.environ['PATH']}",
                          AGENTRYKIT_STATE_DIR=str(self.state), AGENTRYKIT_ROOT=str(self.root))
        base_cfg = cfg(project={"name": "acme-test"}, lead={"mode": "none"}, claude={"config_dir": str(account)})
        self.c = dict(base_cfg, project={"name": "acme-test", "root": str(self.root)}, lead={"mode": "chat"},
                      roles=dict(base_cfg.get("roles", {}), assistant={}))
        self.sess = L.session_name(self.c)

    def tearDown(self):
        L.kill_private_server()
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def layout(self):
        return [p for p in C._panes(self.sess) if p["window_name"] in ("home", "assistant")]

    def chat(self):
        live = [p for p in C._panes(self.sess) if C.is_top_chat(p, "assistant") and p["pane_dead"] != "1"]
        return live[0] if live else None

    def wait_for(self, pred, secs=10.0):
        end = time.time() + secs
        while time.time() < end:
            v = pred()
            if v:
                return v
            time.sleep(0.1)
        self.fail("timed out")

    def wait_chat_started(self):
        return self.wait_for(lambda: (p := self.chat()) and C._proc_state(p["pane_pid"]) in "SR"
                             and "claude" in L.tmux("display-message", "-p", "-t", p["pane_id"],
                                                    "#{pane_current_command}") and p)

    def assert_in_place(self, p):
        win = self.layout()
        ids = [q["pane_id"] for q in win]
        board = next(q for q in win if BOARD in q["pane_start_command"])
        self.assertEqual(len({q["window_id"] for q in win}), 1)     # one top tab, not a new window
        self.assertIn(p["pane_id"], ids)
        left = {q["pane_id"]: int(L.tmux("display-message", "-p", "-t", q["pane_id"], "#{pane_left}")) for q in win}
        self.assertLess(left[p["pane_id"]], left[board["pane_id"]])  # left of the board
        others = [q["pane_id"] for q in win if q["pane_id"] != p["pane_id"]]
        self.assertTrue(all(left[o] > left[p["pane_id"]] for o in others))   # full height: board AND task box right

    def test_kill_9_comes_back_in_place_same_chat(self):
        C.up(self.root, self.c)
        first = self.wait_chat_started()
        os.kill(int(first["pane_pid"]), signal.SIGKILL)
        self.wait_for(lambda: self.chat() is None)
        did = C.keep_top(self.root, self.c)
        self.assertTrue(any("in place" in d for d in did), did)
        again = self.wait_chat_started()
        self.assertNotEqual(again["pane_pid"], first["pane_pid"])
        self.assert_in_place(again)
        runs = [r for r in (self.state / "argv.txt").read_text().splitlines() if "--agent" in r]
        self.assertEqual(len(runs), 2)
        sid = runs[0].split("--session-id ")[-1].split()[0] if "--session-id" in runs[0] else None
        self.assertTrue(sid and sid in runs[1], runs)              # the same chat id both times
        self.assertEqual(C.keep_top(self.root, self.c), [])          # healthy now: nothing to do

    def test_kill_stop_is_continued(self):
        # tmux itself sends SIGCONT to a pane process that stops; the chat must be the same process afterwards
        C.up(self.root, self.c)
        p = self.wait_chat_started()
        os.kill(int(p["pane_pid"]), signal.SIGSTOP)
        time.sleep(0.5)
        C.keep_top(self.root, self.c)
        self.wait_for(lambda: C._proc_state(p["pane_pid"]) in "SR")
        self.assertEqual(self.chat()["pane_pid"], p["pane_pid"])

    def test_ctrl_z_suspended_screen_is_woken(self):
        (self.state / "suspend").write_text("")
        C.up(self.root, self.c)
        p = self.wait_for(lambda: (q := self.chat()) and C.SUSPENDED in L.tmux("capture-pane", "-p", "-t", q["pane_id"]) and q)
        did = C.keep_top(self.root, self.c)
        self.assertTrue(any("woke" in d for d in did), did)
        self.wait_for(lambda: (self.state / "woke").exists())
        self.assertEqual(self.chat()["pane_pid"], p["pane_pid"])     # woken, not restarted

    def test_stray_window_is_joined_and_cockpit_up_repairs(self):
        C.up(self.root, self.c)
        p = self.wait_chat_started()
        L.tmux("break-pane", "-d", "-s", p["pane_id"], "-t", f"={self.sess}:", "-n", "assistant")   # like `ak launch assistant` by hand
        self.assertEqual(len({q["window_id"] for q in self.layout()}), 2)
        did = C.up(self.root, self.c)
        self.assertTrue(any("own tab" in d for d in did), did)
        self.assert_in_place(self.chat())
        self.assertEqual(self.chat()["pane_pid"], p["pane_pid"])

    def test_idle_close_is_not_undone(self):
        C.up(self.root, self.c)
        p = self.wait_chat_started()
        L.tmux("set-option", "-w", "-t", p["window_id"], C.CLOSING_OPT, "1")   # what the idle close does
        os.kill(int(p["pane_pid"]), signal.SIGKILL)
        self.wait_for(lambda: self.chat() is None)
        self.assertFalse(any("in place" in d for d in C.keep_top(self.root, self.c)))

    def assert_atlas_widths(self, p):
        w = int(L.tmux("display-message", "-p", "-t", p["pane_id"], "#{window_width}"))
        pw = int(L.tmux("display-message", "-p", "-t", p["pane_id"], "#{pane_width}"))
        self.assertGreaterEqual(pw, w - C.BOARD_W - 2)              # chat ~109 of 134, board 24

    # the pane under the board
    def lower(self):
        return next(q for q in self.layout() if C._is_lower(q["pane_start_command"]))

    def sizes(self, w, h):
        """{"chat" | "board" | "lower": (columns, rows)} of the home tab in a window of w x h."""
        win = self.layout()
        L.tmux("resize-window", "-t", win[0]["window_id"], "-x", str(w), "-y", str(h))
        out = {}
        for q in win:
            cmd = q["pane_start_command"]
            k = "board" if BOARD in cmd else "lower" if C._is_lower(cmd) else "chat"
            out[k] = tuple(int(x) for x in L.tmux("display-message", "-p", "-t", q["pane_id"], "#{pane_width} #{pane_height}").split())
        return out

    def assert_right_side(self):
        for (w, h), (side, rows) in {(190, 51): (37, 16), (134, 36): (24, 10), (134, 51): (24, 18), (190, 36): (37, 10)}.items():
            self.wait_for(lambda: (s := self.sizes(w, h))["board"][0] == side and s["lower"] == (side, rows) and s["chat"][0] == w - side - 1)

    def test_the_meter_stands_under_the_board_at_every_size(self):
        C.up(self.root, self.c)
        self.wait_chat_started()
        self.assertIn(" ".join(C.METER), self.lower()["pane_start_command"])
        self.assert_right_side()

    def old_box(self):
        """The home tab as an older cockpit has it, with a shell drawing the box."""
        C.up(self.root, self.c)
        self.wait_chat_started()
        low = self.lower()
        L.tmux("respawn-pane", "-k", "-t", low["pane_id"], "sh", "-c", "printf 'New task › '; exec cat", " ".join(C.TASK_BOX))
        self.wait_for(lambda: "New task" in L.tmux("capture-pane", "-p", "-t", low["pane_id"]))
        return low["pane_id"]

    def test_an_open_cockpits_task_box_becomes_the_meter_in_place(self):
        box = self.old_box()
        chat = self.chat()
        self.assertTrue(any("under the board" in d for d in C.keep_top(self.root, self.c)))
        self.assertEqual(self.lower()["pane_id"], box)
        self.assertIn(" ".join(C.METER), self.lower()["pane_start_command"])
        self.assertEqual(self.chat()["pane_pid"], chat["pane_pid"])      # the chat goes on
        self.assert_right_side()
        self.assertEqual(C.swap_box(self.root, self.c), [])

    def test_a_meter_from_before_gets_the_rows_for_its_new_parts(self):
        C.up(self.root, self.c)
        self.wait_chat_started()
        self.sizes(190, 51)
        for old, want in ((14, 16), (20, 20)):               # 20: the owner dragged it
            L.tmux("resize-pane", "-t", self.lower()["pane_id"], "-y", str(old))
            C.swap_box(self.root, self.c)
            self.assertEqual(L.tmux("display-message", "-p", "-t", self.lower()["pane_id"], "#{pane_height}").strip(), str(want))

    def test_a_box_with_something_typed_in_it_waits(self):
        box = self.old_box()
        L.tmux("send-keys", "-t", box, "-l", "half a task")
        self.wait_for(lambda: "half a task" in L.tmux("capture-pane", "-p", "-t", box))
        self.assertEqual(C.swap_box(self.root, self.c), [])
        self.assertIn(" ".join(C.TASK_BOX), self.lower()["pane_start_command"])

    def test_launch_of_the_top_role_respawns_in_home_after_exit(self):
        # `ak launch assistant` after the chat pane is gone (exit, Ctrl+Z gone wrong) never opens a tab
        C.up(self.root, self.c)
        p = self.wait_chat_started()
        L.tmux("kill-pane", "-t", p["pane_id"])
        self.wait_for(lambda: self.chat() is None)
        wins = L.tmux("list-windows", "-t", f"={self.sess}", "-F", "#{window_name}").split()
        pane = L.start_in_cockpit(self.root, self.c, "assistant")
        again = self.wait_chat_started()
        self.assertEqual(again["pane_id"], pane)
        self.assert_in_place(again)
        self.assert_atlas_widths(again)
        self.assertEqual(L.tmux("list-windows", "-t", f"={self.sess}", "-F", "#{window_name}").split(), wins)

    def test_launch_of_the_top_role_while_it_runs_starts_no_second_chat(self):
        C.up(self.root, self.c)
        p = self.wait_chat_started()
        n = len(L.tmux("list-windows", "-t", f"={self.sess}").splitlines())
        self.assertEqual(L.start_in_cockpit(self.root, self.c, "assistant"), p["pane_id"])
        self.assertEqual(len(L.tmux("list-windows", "-t", f"={self.sess}").splitlines()), n)
        self.assertEqual(len([q for q in C._panes(self.sess) if C.is_top_chat(q, "assistant")]), 1)

    def test_restart_assistant_same_tab_same_chat(self):
        C.up(self.root, self.c)
        first = self.wait_chat_started()
        out = C.restart_top(self.root, self.c)
        self.assertIn("in place", out)
        again = self.wait_for(lambda: (p := self.wait_chat_started()) and p["pane_pid"] != first["pane_pid"] and p)
        self.assert_in_place(again)
        self.assertEqual(len([p for p in C._panes(self.sess) if C.is_top_chat(p, "assistant")]), 1)

    def test_ctrl_z_binding_is_accepted_by_tmux(self):
        from agentrykit import cockpitbar as CB
        C.up(self.root, self.c)
        CB.bind_keys()
        self.assertIn("Ctrl+Z is off for chats here", L.tmux("list-keys", "-T", "root", "C-z"))

    def test_home_tab_named_window_is_the_top_window(self):
        p = C.top_plan([pane("@1", "%2", BOARD, name="home"), pane("@3", "%5", CHAT, role="assistant")], "assistant")
        self.assertEqual((p["do"], p["pane"]), ("join", "%5"))

    def test_restart_cap(self):
        C.up(self.root, self.c)
        t0 = time.time()
        for i in range(C.REPAIR_CAP[0]):
            p = self.wait_chat_started()
            os.kill(int(p["pane_pid"]), signal.SIGKILL)
            self.wait_for(lambda: self.chat() is None)
            self.assertTrue(any("in place" in d for d in C.keep_top(self.root, self.c, now=t0 + i)))
        p = self.wait_chat_started()
        os.kill(int(p["pane_pid"]), signal.SIGKILL)
        self.wait_for(lambda: self.chat() is None)
        self.assertTrue(any("left alone" in d for d in C.keep_top(self.root, self.c, now=t0 + 5)))


if __name__ == "__main__":
    unittest.main()
