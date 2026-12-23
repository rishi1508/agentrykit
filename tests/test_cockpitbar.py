"""The cockpit frame: bar, role tabs, keys, menu, tick."""
from __future__ import annotations

import io
import unittest
from unittest import mock

from agentrykit import cockpitbar as CB
from agentrykit import launch as L

IN_KIT = "#{m:agentrykit-*,#{session_name}}"



def each(fn):
    """A tmux mock that sees a batched call (commands joined by ";", CB.sync_win_opts) one command at a time."""
    def run(*a, **k):
        if ";" not in a:
            return fn(*a, **k)
        out, cmd = [], []
        for x in [*a, ";"]:
            if x != ";":
                cmd.append(x)
                continue
            if cmd[:3] == ["display-message", "-p", CB._MARK]:
                out.append(CB._MARK + "\n")
            elif cmd:
                r = fn(*cmd, **k)
                out.append(r if not r or r.endswith("\n") else r + "\n")
            cmd = []
        return "".join(out)
    return run

class Bar(unittest.TestCase):
    def test_bar_is_set_on_the_session_with_the_project_name(self):
        calls = []
        with mock.patch.object(L, "tmux", side_effect=lambda *a, **k: calls.append(a) or ""):
            L.own_session("agentrykit-acmecorp-1", "acmecorp")
        opts = {a[3]: a[4] for a in calls if a[:2] == ("set-option", "-t")}
        self.assertIn(" ACMECORP ☰ ", opts["status-left"])
        self.assertEqual(opts["status-left-length"], str(len("ACMECORP") + 7))
        self.assertEqual(opts["status-right-length"], "24")
        self.assertIn("☰ Menu", opts["status-right"])
        self.assertIn("%H:%M", opts["status-right"])
        self.assertIn("cockpit tick '#{session_name}'", opts["status-right"])
        self.assertNotIn("Alt+", opts["status-right"])                # hints live in the menu, not the bar
        self.assertEqual(opts["status-position"], "top")
        self.assertEqual(opts["set-titles-string"], "acmecorp · #W")
        for v in opts.values():
            self.assertNotIn("atlas", v.lower())


class Keys(unittest.TestCase):
    def run_bind(self, existing: dict[str, str], saved: dict[str, str] | None = None):
        calls, saved = [], dict(saved or {})

        def tmux(*a, **k):
            calls.append(a)
            if a[:3] == ("list-keys", "-T", "root"):
                b = existing.get(a[3])
                return f"bind-key    -T root {a[3]} {b}" if b else ""
            if a[:2] == ("show-options", "-gqv"):
                return saved.get(a[2], "")
            if a[:2] == ("set-option", "-g"):
                saved[a[2]] = a[3]
            return ""
        with mock.patch.object(L, "tmux", side_effect=tmux):
            CB.bind_keys()
        return {a[2]: a[3:] for a in calls if a[0] == "bind-key"}, saved

    def test_every_atlas_key_is_bound_only_for_kit_sessions(self):
        binds, _ = self.run_bind({})
        for key in ("M-1", "M-9", "M-[", "M-]", "M-Left", "M-Enter", "M-h", "M-s", "M-q", "M-m",
                    "MouseUp1StatusLeft", "MouseUp1StatusRight", "MouseUp3Pane"):
            self.assertEqual(binds[key][:3], ("if-shell", "-F", IN_KIT), key)
        self.assertEqual(binds["M-1"][3:], ("select-window -t :1", "send-keys M-1"))
        self.assertIn("cockpit menu '#{client_name}' '#{pane_id}'", binds["M-m"][3])
        self.assertEqual(len(binds["MouseUp1StatusLeft"]), 4)        # unbound mouse: nothing outside the kit

    def test_the_users_own_binding_stays_outside_the_kit_and_survives_a_rerun(self):
        mine = "run-shell \"my-menu '#{client_name}'\""
        binds, saved = self.run_bind({"M-m": mine})
        self.assertEqual(binds["M-m"][4], mine)
        ours = " ".join(("if-shell", "-F", IN_KIT, *binds["M-m"][3:]))
        binds2, _ = self.run_bind({"M-m": ours}, saved)             # our binding is now in place: re-run
        self.assertEqual(binds2["M-m"][4], mine)


class Tabs(unittest.TestCase):
    def test_a_chat_goes_into_its_role_tab_and_the_idle_pane_goes(self):
        calls = []

        def tmux(*a, **k):
            calls.append(a)
            if a[0] == "list-panes":
                return CB.SEP.join(["@3", "developer", "%9", "1"]) + "\n" + CB.SEP.join(["@1", "home", "%1", ""])
            if a[0] == "split-window":
                return "%12\n"
            return ""
        with mock.patch.object(L, "tmux", side_effect=tmux):
            self.assertEqual(CB.place_pane("agentrykit-x", "developer", "/r", ["claude"]), "%12")
        self.assertIn(("kill-pane", "-t", "%9"), calls)
        self.assertIn(("select-layout", "-t", "@3", "tiled"), calls)
        self.assertFalse(any(a[0] == "new-window" for a in calls))

    def test_no_tab_yet_opens_one_named_after_the_role(self):
        calls = []

        def tmux(*a, **k):
            calls.append(a)
            return {"new-window": "%5\n", "display-message": "@7\n"}.get(a[0], "")
        with mock.patch.object(L, "tmux", side_effect=tmux):
            CB.place_pane("agentrykit-x", "qa", "/r", ["claude"])
        nw = next(a for a in calls if a[0] == "new-window")
        self.assertEqual(nw[nw.index("-n") + 1], "qa")

    def test_tick_marks_working_idle_and_empty_tabs(self):
        sets = {}
        rows = [["@1", "home", "0", "%1", "0", "", ""], ["@2", "status", "1", "%2", "0", "", ""],
                ["@3", "developer", "2", "%3", "0", "", ""], ["@4", "reviewer", "3", "%4", "0", "1", ""],
                ["@5", "qa", "4", "%5", "0", "", ""]]

        def tmux(*a, **k):
            if a[0] == "show-options" and CB.OPT_ROLES in a:
                return "developer reviewer qa"
            if a[0] == "show-options" and CB.OPT_ROOT in a:
                return "/r"
            if a[0] == "list-panes":
                return "\n".join(CB.SEP.join(r) for r in rows)
            if a[0] == "list-keys":
                return f"bind-key -T root M-m if-shell -F x \"run-shell '{CB.MARK} menu'\""
            if a[0] == "set-option":
                sets[(a[3], a[4])] = a[5]
            if a[0] == "display-message":
                return {"@3": "2", "@4": "3", "@5": "4", "@1": "0", "@2": "1"}[a[3].split(":")[-1]]
            return ""
        screens = {"%3": "✶ Working… (2m 16s · ↓ 9.7k tokens)\n", "%5": "> \n"}
        with mock.patch.object(L, "tmux", side_effect=each(tmux)):
            CB.tick("agentrykit-x", capture=lambda p: screens.get(p, ""))
        self.assertEqual(sets[("@3", "@live")], "2")
        self.assertEqual(sets[("@3", "@cueplain")], "●")
        self.assertEqual(sets[("@5", "@live")], "1")
        self.assertEqual(sets[("@4", "@live")], "0")
        self.assertNotIn(("@1", "@live"), sets)                       # home and status are never marked
        self.assertNotIn(("@2", "@live"), sets)

    def test_a_stale_mark_on_home_is_cleared_and_a_lost_account_shows_a_red_cross(self):
        unset, cue = [], CB._cue([{"pane": "%3", "dead": "0", "idle": "", "account": "/a/.claude-x"}],
                                 lambda p: "> \n", lost=frozenset({"/a/.claude-x"}))
        self.assertEqual(cue[0], 3)
        self.assertIn("✕", cue[1])
        rows = [["@1", "home", "0", "%1", "0", "", ""]]

        def tmux(*a, **k):
            if a[0] == "show-options" and CB.OPT_ROLES in a:
                return "x"
            if a[0] == "list-panes":
                return "\n".join(CB.SEP.join(r) for r in rows)
            if a[0] == "show-options" and a[1] == "-wqv":
                return "1"
            if a[:2] == ("set-option", "-wu"):
                unset.append(a[4])
            return ""
        with mock.patch.object(L, "tmux", side_effect=each(tmux)), mock.patch.object(CB, "open_role_tab"), \
                mock.patch.object(CB, "keys_ok", return_value=True):
            CB.tick("agentrykit-x", capture=lambda p: "")
        self.assertEqual(sorted(unset), ["@cue", "@cueplain", "@live"])


def rows(items):
    """display-menu's args as (name, key, command); a lone "" is a separator."""
    out, i = [], 0
    while i < len(items):
        if items[i] == "":
            i += 1
            continue
        out.append(tuple(items[i:i + 3]))
        i += 3
    return out


class Menu(unittest.TestCase):
    def test_menu_matches_the_atlas_items(self):
        items = CB.menu_items("agentrykit-x", {"id": "%3", "role": "developer", "ticket": "T-9",
                                               "name": "acmecorp Developer T-9"},
                              ["developer", "reviewer"], "assistant", set(), "/dev/pts/1", "/r")
        names = [r[0] for r in rows(items)]
        for want in ("Add a task for your assistant", "Open the inbox (long notes)", "Task board",
                     "Team status and Claude usage", "Go to a role…", "Bring a role in to work…",
                     "-acmecorp Developer T-9", "  Fresh chat (new, catches up from files)", "  Nudge it to carry on",
                     "  Full screen on/off", "Model / effort for a role…", "Leave the cockpit (agents keep running)"):
            self.assertIn(want, names)
        keys = {r[0]: r[1] for r in rows(items)}
        self.assertEqual(keys["Task board"], "b")
        self.assertEqual(keys["Leave the cockpit (agents keep running)"], "q")
        self.assertFalse(any("atlas" in x.lower() for x in items))

    def test_top_chat_gets_restart(self):
        items = CB.menu_items("s", {"id": "%1", "role": "assistant"}, [], "assistant", {"assistant"}, "c")
        names = [r[0] for r in rows(items)]
        self.assertIn("  Restart this chat (keeps its history)", names)
        self.assertNotIn("  Fresh chat (new, catches up from files)", names)

    def test_keys_text_names_no_other_product(self):
        self.assertNotIn("atlas", CB.KEYS_TEXT.lower())
        self.assertIn("Alt+m", CB.KEYS_TEXT)


class Idle(unittest.TestCase):
    def test_idle_pane_draws_one_line(self):
        out = io.StringIO()
        with mock.patch("time.sleep", side_effect=KeyboardInterrupt), mock.patch("signal.signal"):
            with self.assertRaises(KeyboardInterrupt):
                CB.idle_pane("qa", out)
        self.assertIn("No qa chat is running", out.getvalue())


if __name__ == "__main__":
    unittest.main()
