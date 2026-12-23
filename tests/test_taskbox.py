"""The cockpit's task box: type a task, Enter; the top chat gets it, or a ticket is filed."""
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import board as B
from agentrykit import guard, ownerstate
from agentrykit import owner as TB_owner
from agentrykit import inbox
from agentrykit import taskbox as TB

WITH_TOP = {"project": {"name": "shop"}, "roles": {"assistant": {}, "developer": {}}}
NO_TOP = {"project": {"name": "shop"}, "roles": {"developer": {}}, "lead": {"mode": "none"}}


class TaskBoxTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        env = mock.patch.dict(os.environ, {"AGENTRYKIT_STATE_DIR": str(self.root / "state")})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(self.tmp.cleanup)
        self.board = B.Board(B.kit_state_dir(self.root))
        self.sent = []

    def deliver(self, root, cfg, text):
        self.sent.append(text)
        return "tmux"

    def test_with_a_top_chat_it_goes_to_the_inbox_and_the_top_chat_is_told(self):
        msg = TB.submit(self.root, WITH_TOP, "  dark mode\non the web page ", deliver=self.deliver)
        self.assertEqual(msg, "Added. Your Assistant is on it.")
        items = inbox.Inbox(self.board).open_items()
        self.assertEqual([i["text"] for i in items], ["dark mode on the web page"])
        self.assertEqual(len(self.sent), 1)
        self.assertIn(items[0]["id"], self.sent[0])
        self.assertIn("dark mode on the web page", self.sent[0])
        self.assertEqual(self.board.all(), [])

    def test_without_a_top_chat_it_files_a_ticket(self):
        msg = TB.submit(self.root, NO_TOP, "Add /health", deliver=self.deliver)
        t = self.board.all()[0]
        self.assertEqual(msg, f"Added {B.shown(t['id'])}. It starts when a chat is free.")
        self.assertEqual((t["role"], t["title"]), ("developer", "Add /health"))
        self.assertEqual(self.sent, [])

    def test_the_box_shows_the_result_above_the_next_prompt_and_never_a_shell_command(self):
        typed = iter(["", "Add /health"])

        def inp(prompt):
            self.assertEqual(prompt, TB.PROMPT)
            try:
                return next(typed)
            except StopIteration:
                raise EOFError
        out = io.StringIO()
        self.assertEqual(TB.run(self.root, NO_TOP, inp=inp, out=out), 0)
        text = out.getvalue()
        self.assertIn(f"Added {B.shown('T-1')}.", text)
        self.assertIn(TB.HINT, text)
        self.assertNotIn("ak ", text)

    def test_a_failure_says_so_and_the_box_keeps_running(self):
        typed = iter(["x"])

        def inp(prompt):
            try:
                return next(typed)
            except StopIteration:
                raise EOFError
        out = io.StringIO()
        with mock.patch.object(TB, "submit", side_effect=RuntimeError("disk full")):
            self.assertEqual(TB.run(self.root, NO_TOP, inp=inp, out=out), 0)
        self.assertIn("Could not add that (disk full). Press ↑ then Enter to try again.", out.getvalue())


    def test_a_resize_while_typing_redraws_the_box_and_keeps_the_line(self):
        import signal
        if not hasattr(signal, "SIGWINCH"):
            self.skipTest("no SIGWINCH here")
        out = io.StringIO()
        out.isatty = lambda: True
        before = signal.getsignal(signal.SIGWINCH)

        def inp(prompt):
            os.kill(os.getpid(), signal.SIGWINCH)      # the pane is dragged narrower mid-line
            raise EOFError
        with mock.patch.dict(os.environ, {"TMUX_PANE": ""}), \
                mock.patch.object(TB.shutil, "get_terminal_size", return_value=os.terminal_size((20, 6))):
            self.assertEqual(TB.run(self.root, NO_TOP, inp=inp, out=out), 0)
        text = out.getvalue()
        self.assertEqual(text.count("\x1b[2J"), 2)                   # drawn, then drawn again for the new size
        self.assertIn(TB.term.clip(TB.HINT, 20), text)                 # the hint fits the 20-column pane
        self.assertIn(TB.PROMPT.rstrip(), text.split("\x1b[2J")[-1])  # the prompt is back after the redraw
        self.assertIs(signal.getsignal(signal.SIGWINCH), before)       # the old handler is restored


class ModeLineTest(unittest.TestCase):
    """The box shows the permission mode and Shift+Tab toggles it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "proj"
        self.root.mkdir()
        env = mock.patch.dict(os.environ, {"AGENTRYKIT_STATE_DIR": str(Path(self.tmp.name) / "state"),
                                           "XDG_STATE_HOME": str(Path(self.tmp.name) / "xdg")})
        env.start()
        os.environ.pop("AGENTRYKIT_47", None)
        self.addCleanup(env.stop)
        self.addCleanup(self.tmp.cleanup)
        own = mock.patch.object(TB_owner, "refusal", return_value=None)   # the owner's own pane
        own.start()
        self.addCleanup(own.stop)

    def run_box(self, typed: list[str]) -> str:
        it = iter(typed)

        def inp(prompt):
            try:
                return next(it)
            except StopIteration:
                raise EOFError
        out = io.StringIO()
        self.assertEqual(TB.run(self.root, NO_TOP, inp=inp, out=out), 0)
        return out.getvalue()

    def test_normal_by_default_with_the_key_to_change_it(self):
        text = self.run_box([])
        self.assertIn("Mode: normal\nfrom the machine default\n⇧Tab: 47 here\n", text)
        self.assertTrue(all(len(x) <= 24 for v in (TB.FROM, TB.NEXT) for x in v.values()))  # fits the 24-col pane

    def test_shift_tab_cycles_this_project_then_every_project_then_normal(self):
        text = self.run_box([TB.MARK, "half typed" + TB.MARK, TB.MARK])
        frames = text.split(TB.HINT)
        self.assertIn("AK-47 · no blockers\nfrom this project\n⇧Tab: 47 everywhere", frames[1])
        self.assertIn("AK-47 · no blockers\nfrom the machine default\n⇧Tab: back to normal", frames[2])
        self.assertIn("Mode: normal\nfrom the machine default", frames[3])
        self.assertEqual(guard.mode47_owner(), {})
        self.assertFalse(guard.mode47_on(self.root))
        self.assertEqual(B.Board(B.kit_state_dir(self.root)).all(), [])   # a toggle never files a task

    def test_the_toggle_writes_the_switches_the_guard_reads(self):
        TB.toggle(self.root)
        self.assertTrue(guard.mode47_on(self.root))
        self.assertEqual(TB.mode(self.root), (True, "project"))
        TB.toggle(self.root)
        self.assertEqual(guard.mode47_owner(), {"_default": True})
        TB.toggle(self.root)
        self.assertFalse(guard.mode47_on(self.root))

    def test_a_project_switch_off_shows_as_this_project(self):
        ownerstate.set_mode47(None, True)
        ownerstate.set_mode47(self.root, False)
        self.assertEqual(TB.mode_lines(TB.mode(self.root)), ["Mode: normal", "from this project", "⇧Tab: 47 here"])

    def test_a_refusal_is_shown_and_nothing_changes(self):
        with mock.patch.object(TB_owner, "refusal", return_value="not here"):
            text = self.run_box([TB.MARK])
        self.assertIn("not here", text)
        self.assertEqual(guard.mode47_owner(), {})

    def test_an_ak_47_run_cannot_be_toggled_off(self):
        tok = ownerstate.new_mode47_run()
        with mock.patch.dict(os.environ, {"AGENTRYKIT_47": tok}):
            text = self.run_box([TB.MARK])
        self.assertIn("from this run (ak --47)", text)
        self.assertIn("it ends with the run", text)

    def test_a_change_elsewhere_repaints(self):
        import signal
        out = io.StringIO()
        out.isatty = lambda: True

        def inp(prompt):
            ownerstate.set_mode47(self.root, True)          # `ak config set launch.mode47 true` elsewhere
            os.kill(os.getpid(), signal.SIGALRM)            # the poll tick
            raise EOFError
        with mock.patch.dict(os.environ, {"TMUX_PANE": ""}):
            TB.run(self.root, NO_TOP, inp=inp, out=out)
        self.assertIn("47 · no blockers", out.getvalue().split("\x1b[2J")[-1])


if __name__ == "__main__":
    unittest.main()
