"""Cockpit panels: plugins register views the board pane shows under p."""
import unittest

from agentrykit import boardpane as P
from agentrykit import plugin_api as PA
from agentrykit import plugins as PL
from plugin_helpers import PluginEnv


class ApiTest(unittest.TestCase):
    def api(self, panel=True):
        m = PL.manifest_from_dict({"plugin": {"name": "xp", "version": "0.1.0", "api": 1, "module": "xp_plugin"},
                                   "hooks": {"panel": panel}})
        return PL.Api(m)

    def test_needs_the_grant_and_checks_keys(self):
        a = self.api()
        a.panel("Deploys", lambda c, w, h: [], {"A": ("arm", lambda c: "")})
        self.assertEqual(a.panels[0][0], "Deploys")
        for bad in ({"q": ("x", lambda c: "")}, {"AB": ("x", lambda c: "")}, {"A": ("x",)}, {" ": ("x", print)}):
            with self.assertRaises(PL.PluginError):
                a.panel("S", lambda c, w, h: [], bad)
        with self.assertRaises(PL.PluginError):
            a.panel("", lambda c, w, h: [])
        with self.assertRaises(PL.PluginError):
            self.api(panel=False).panel("Deploys", lambda c, w, h: [])


class LoadedTest(unittest.TestCase):
    def setUp(self):
        self.env = PluginEnv()
        self.root = self.env.root
        self.env.install("panelled")

    def tearDown(self):
        self.env.cleanup()

    def test_panels_lines_and_actions_never_raise(self):
        ps = PA.panels(self.root)
        self.assertEqual([p.title for p in ps], ["Deploys", "Broken"])
        deploys, broken = ps
        lines = PA.panel_lines(self.root, deploys, 40, 10)
        self.assertEqual(len(lines), 10)
        self.assertTrue(all(len(x) <= 40 for x in lines))
        self.assertIn("panel failed: ValueError: no data", PA.panel_lines(self.root, broken, 80, 5)[0])
        self.assertEqual(PA.panel_action(self.root, deploys, "A"), "armed")
        self.assertIn("run: failed: RuntimeError", PA.panel_action(self.root, deploys, "r"))
        self.assertEqual(PA.panel_action(self.root, deploys, "z"), "")
        self.assertIn("panel:Deploys", PA.registered(PA.loaded(self.root).apis["panelled"]))

    def test_escape_hatch_hides_panels(self):
        import os
        os.environ["AGENTRYKIT_NO_PLUGINS"] = "1"
        try:
            self.assertEqual(PA.panels(self.root), [])
        finally:
            os.environ.pop("AGENTRYKIT_NO_PLUGINS")


class ViewTest(unittest.TestCase):
    def view(self, ps):
        return P.View(lambda: [], size=lambda: (40, 12), panels=lambda: ps,
                      panel_lines=lambda p, w, h: [f"{p.title} body"])

    def ps(self):
        f = lambda c: ""                                            # noqa: E731
        return [PA.Panel("capacity", "Deploys", None, {"A": ("arm", f), "r": ("run", f)}),
                PA.Panel("other", "Other", None, {})]

    def test_p_opens_tab_cycles_keys_go_to_the_plugin_esc_back(self):
        v = self.view(self.ps())
        self.assertIsNone(v.key("v"))
        self.assertEqual(v.mode, "panels")
        out = v.lines()
        self.assertIn("[Deploys]", out[0])
        self.assertIn("Deploys body", out)
        self.assertIn("A arm", out[-1])
        self.assertEqual(v.key("A"), "panel:A")
        self.assertEqual(v.key("r"), "panel:r")              # r is the plugin's here, not review
        v.key("\t")
        self.assertIn("[Other]", v.lines()[0])
        self.assertIsNone(v.key("A"))                         # Other has no A
        v.key("h")
        self.assertIn("[Deploys]", v.lines()[0])
        v.key("\x1b")
        self.assertEqual(v.mode, "list")
        self.assertEqual(v.key("q"), "quit")

    def test_footer_keeps_the_keys_when_narrow(self):
        f = lambda c: ""                                            # noqa: E731
        p = PA.Panel("capacity", "Deploys", None, {"A": ("arm/disarm the external engine", f),
                                                 "r": ("run the external commands now", f)})
        v = P.View(lambda: [], size=lambda: (40, 12), panels=lambda: [p], panel_lines=lambda p, w, h: [])
        v.key("v")
        self.assertEqual(v.lines()[-1], "A arm/disarm · r run · Esc back")
        v.size = lambda: (20, 12)
        self.assertEqual(v.lines()[-1], "A · r · Esc back")

    def test_no_panels_says_so(self):
        v = self.view([])
        v.key("v")
        self.assertIn("No panels", v.lines()[0])

    def test_help_names_the_key_and_each_panel_key(self):
        self.assertTrue(any("v  plugin panels" in x for x in P.help_lines(60, 80)))
        lines = P.help_lines(60, 80, panels=self.ps())
        self.assertTrue(any("A  Deploys: arm (on panels)" in x for x in lines), lines)
        v = self.view(self.ps())
        v.size = lambda: (60, 80)
        v.key("?")
        self.assertTrue(any("Deploys: run" in x for x in v.lines()))

    def test_palette_finds_v_and_every_panel_action(self):
        from agentrykit import palette
        self.assertEqual(palette.by_key("v").name, "view.panels")
        self.assertEqual(sum(e.key == "v" for e in palette.entries()), 1)
        P._PANELS[:] = [self.ps]
        try:
            names = [e.name for e in palette.search("deploys")]
            self.assertIn("panel.capacity.Deploys.A", names)
            self.assertIn("panel.capacity.Deploys.r", names)
        finally:
            P._PANELS[:] = []
        v = self.view(self.ps())
        v.key(":")
        for ch in "panels":
            v.key(ch)
        v.key("\r")
        self.assertEqual(v.mode, "panels")


if __name__ == "__main__":
    unittest.main()
