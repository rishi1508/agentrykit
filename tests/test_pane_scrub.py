"""Live panes keep no scrollback, roomy screens open in a tmux popup, the role editor
shows the brief read-only above your additions, and the task pane has no cost line."""
import io
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import boardpane, roles, term
from test_roles import CFG, project, run


class TtyOut(io.StringIO):
    def isatty(self):
        return True


class FakeView:
    """Three refreshes of the same frame, then an action, then quit."""

    def __init__(self):
        self.keys = ["", "", "x", "", "q"]

    def refresh(self):
        pass

    def size(self):
        return (40, 10)

    def lines(self):
        return ["YOUR TASKS", "T-1 a row"]

    def key(self, k):
        return {"x": "palette:y", "q": "quit"}.get(k)

    def selected(self):
        return None


class Guard:
    def __init__(self):
        self.ticks = []

    def tick(self, scrub):
        self.ticks.append(scrub)


class LoopTest(unittest.TestCase):
    def test_full_clear_first_and_after_another_screen_scrub_each_new_frame(self):
        out, view, g = TtyOut(), FakeView(), Guard()
        boardpane.loop(view, 0, out, lambda s: view.keys.pop(0), lambda a, t: out.write("OTHER SCREEN\n"), guard=g)
        calls = [x for x in g.ticks if x]
        text = out.getvalue()
        frames = text.split(boardpane.draw(view.lines()))
        self.assertEqual(len(frames) - 1, 2, "drawn once, then again only after the other screen")
        self.assertTrue(frames[0].endswith(term.CLEAR))
        self.assertTrue(frames[1].endswith("OTHER SCREEN\n" + term.CLEAR))
        self.assertTrue(text.endswith(term.CLEAR + boardpane.CLOSED + "\n"))
        self.assertEqual(len(calls), 3, "scrubbed after each frame and on close")

    def test_a_buffer_is_never_scrubbed(self):
        view, g = FakeView(), Guard()
        boardpane.loop(view, 0, io.StringIO(), lambda s: view.keys.pop(0), guard=g)
        self.assertEqual(g.ticks, [])


class TmuxHelpersTest(unittest.TestCase):
    def test_scrub_clears_this_panes_history_only_in_tmux(self):
        with mock.patch("subprocess.run") as r:
            term.scrub({})
            r.assert_not_called()
            term.scrub({"TMUX_PANE": "%7"})
            self.assertEqual(r.call_args.args[0], ["tmux", "-u", "clear-history", "-t", "%7"])

    def test_popup_needs_tmux_and_never_nests(self):
        with mock.patch("subprocess.run") as r:
            self.assertFalse(term.popup(["vi", "f"], "t", env={}))
            self.assertFalse(term.popup(["vi", "f"], "t", env={"TMUX": "x", "TMUX_PANE": "%1", term.POPUP_ENV: "1"}))
            r.assert_not_called()
            r.return_value.returncode = 0
            self.assertTrue(term.popup(["vi", "my file"], "Edit", cwd="/p", env={"TMUX": "x", "TMUX_PANE": "%1"}))
            cmd = r.call_args.args[0]
            self.assertEqual(cmd[:3], ["tmux", "-u", "display-popup"])
            for a in ("-E", "90%", "85%", f"{term.POPUP_ENV}=1", "/p"):
                self.assertIn(a, cmd)
            self.assertEqual(cmd[-1], "vi 'my file'")
            r.return_value.returncode = 1          # no client to show it on: the caller runs it in place
            self.assertFalse(term.popup(["vi"], "t", env={"TMUX": "x", "TMUX_PANE": "%1"}))

    def test_settings_from_the_board_pane_opens_in_a_popup(self):
        with mock.patch.object(term, "popup", return_value=True) as p, \
                mock.patch("agentrykit.settings.open_screen") as inplace:
            boardpane._settings(mock.Mock(root="/proj"))
            inplace.assert_not_called()
            argv = p.call_args.args[0]
            self.assertEqual(argv[-1], "settings")
            self.assertEqual(p.call_args.kwargs["cwd"], "/proj")


def seeing_editor(d: Path, append: str) -> str:
    """An editor that keeps a copy of what it was shown, then adds a line."""
    s = d / "ed2.py"
    s.write_text("import sys, shutil\nshutil.copy(sys.argv[1], sys.argv[1] + '.seen')\n"
                 f"open(sys.argv[1], 'a').write({append!r})\n")
    return f"{sys.executable} {s}"


class EditViewTest(unittest.TestCase):
    def test_additions_show_the_filled_brief_read_only_and_save_only_yours(self):
        with project(CFG) as root, mock.patch.dict(os.environ, {"VISUAL": "", "TMUX": "", "TMUX_PANE": "",
                                                                 "EDITOR": seeing_editor(root.parent, "- terse\n")}):
            code, out = run("roles", "edit", "developer", "--project", "--prefs")
            self.assertEqual(code, 0, out)
            p = roles.project_role_path(root, "developer")
            seen = Path(str(p) + ".seen").read_text()
            self.assertTrue(seen.startswith(roles.VIEW_START))
            self.assertIn("## Ticket steps", seen)
            self.assertNotIn("{{project}}", seen.split(roles.VIEW_END)[0])
            self.assertEqual(p.read_text(), "## My preferences\n- \n- terse\n")
            self.assertIn("- terse", roles.role_text(root, "developer"))

    def test_whole_brief_edit_explains_the_placeholders(self):
        with project(CFG) as root, mock.patch.dict(os.environ, {"VISUAL": "", "TMUX": "", "TMUX_PANE": "",
                                                                 "EDITOR": seeing_editor(root.parent, "")}):
            run("roles", "edit", "developer")
            p = roles.project_role_path(root, "developer")
            view = Path(str(p) + ".seen").read_text().split(roles.VIEW_END)[0]
            self.assertIn("{{project}} = ", view)
            self.assertFalse(p.exists(), "unchanged: not kept, view and all")

    def test_a_kept_view_never_reaches_the_brief(self):
        body, prefs, _ = roles.split_override(f"{roles.VIEW_START}\nold brief\n{roles.VIEW_END}\n\n## My preferences\n- x\n")
        self.assertEqual((body, prefs), ("", "- x"))


class NoCostLineTest(unittest.TestCase):
    def test_board_watch_passes_no_cost_line(self):
        from agentrykit import board as B
        src = Path(B.__file__).read_text()
        self.assertNotIn("extra=lambda: cost_footer()", src)


if __name__ == "__main__":
    unittest.main()
