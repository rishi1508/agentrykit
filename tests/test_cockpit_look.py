"""The cockpit's look: the bar, the ☰ menu's role instructions / team rules / rename, the user
words (Manager, default). The top chat's placement is tested on a real
private tmux server in tests/test_top_revive.py."""
import io
import sys
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import cockpitbar as CB
from agentrykit import registry as G
from agentrykit import roles as R
from agentrykit import settings as S
from test_settings import project


class Bar(unittest.TestCase):
    def test_left_is_the_project_in_capitals_and_right_is_menu_and_clock_only(self):
        self.assertIn(" ATLAS ☰ ", CB.left("atlas"))
        self.assertEqual(CB.left_len("atlas"), 12)                 # fits the name and the menu
        r = CB.right()
        self.assertTrue(r.endswith("#[bg=#3a3a3a,fg=#ffffff,bold] ☰ Menu #[default] #[fg=#d0d0d0]%H:%M "), r)
        self.assertEqual(CB.RIGHT_LEN, 24)
        self.assertNotIn("Alt+", r)


class Menu(unittest.TestCase):
    def items(self, pane=None):
        m = CB.menu_items("agentrykit-x", pane or {}, ["developer"], "assistant", set(), "c", "/r")
        out, i = {}, 0
        while i < len(m):
            if m[i] == "":
                i += 1
                continue
            out[m[i].strip()] = (m[i + 1], m[i + 2])
            i += 3
        return out

    def test_role_instructions_team_rules_and_rename_are_one_click_from_the_menu(self):
        it = self.items()
        self.assertIn("settings open --section instructions", it["Role instructions…"][1])
        self.assertIn("cockpit rules", it["Team rules…"][1])
        self.assertIn("cockpit rename", it["Rename this project…"][1])
        self.assertIn("cockpit keys --wait", it["Keys and help"][1])      # the bar's old hints live here

    def test_a_chat_s_own_section_edits_its_role(self):
        it = self.items({"id": "%5", "role": "developer", "name": "developer 1"})
        key, cmd = it["Edit this role's instructions"]
        self.assertEqual(key, "I")                                     # i is the inbox
        self.assertIn("settings open --role developer", cmd)
        keys = [v[0] for v in it.values() if v[0]]
        self.assertEqual(len(keys), len(set(keys)), keys)              # no key twice

    def test_rename_popup_renames_through_the_one_rename(self):
        out = io.StringIO()
        with mock.patch("agentrykit.rename.apply", return_value=["tabs: acme → shop"]) as ap, \
                mock.patch.object(CB.time, "sleep"):
            CB.rename_popup(Path("/r"), inp=lambda _p: "shop", out=out)
        ap.assert_called_once_with(Path("/r"), "shop")
        self.assertIn("tabs: acme → shop", out.getvalue())

    def test_rules_popup_creates_the_rules_file_and_opens_it(self):
        with project() as root:
            seen = []
            with mock.patch.object(CB.subprocess, "run", side_effect=lambda a, **k: seen.append(a)):
                CB.rules_popup(root, editor="true")
            self.assertTrue(seen and Path(seen[0][-1]).is_file(), seen)


class Words(unittest.TestCase):
    def test_lead_is_shown_as_manager_and_layers_as_default(self):
        self.assertEqual(S.role_label("lead"), "Manager")
        self.assertIn("Manager", S.HINT)
        with project() as root:
            m = S.Settings(root)
            vals = {it.key: it.value for it in m.items("instructions") if it.kind != "roles-link"}
            self.assertEqual(set(vals.values()), {"default"})
            self.assertTrue(all("shipped" not in it.value for it in m.items("instructions")))

    def test_project_section_starts_with_rename(self):
        with project() as root:
            m = S.Settings(root)
            m.register()
            first = m.items("project")[0]
            name = G.resolve(str(root)).name
        self.assertEqual((first.kind, first.label, first.value), ("rename", "Rename this project", name))

    def test_a_preference_added_in_settings_is_in_that_role_s_next_brief(self):
        with project() as root:
            S.Settings(root).add_preference("reviewer", "Ask for a test on every new path")
            brief = R.render_role(root, "reviewer")
            other = R.render_role(root, "developer")
        self.assertIn("Ask for a test on every new path", brief)
        self.assertNotIn("Ask for a test on every new path", other)


if __name__ == "__main__":
    sys.exit(unittest.main())
