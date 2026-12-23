"""The command palette registry: register, keys, search, overlay and help-bar lines."""
import unittest

from agentrykit import palette as PL


class RegistryTest(unittest.TestCase):
    def setUp(self):
        self.snap = PL.reset_for_tests()

    def tearDown(self):
        PL.restore(self.snap)

    def test_register_refuses_a_taken_name_or_key(self):
        PL.register(PL.Entry("x.one", "One thing", key="Z", group="View"))
        with self.assertRaises(PL.PaletteError):
            PL.register(PL.Entry("x.one", "Again", group="View"))
        with self.assertRaises(PL.PaletteError):
            PL.register(PL.Entry("x.two", "Two", key="Z", group="View"))
        with self.assertRaises(PL.PaletteError):
            PL.register(PL.Entry("x.bad", "Bad group", group="Nope"))
        PL.register(PL.Entry("x.one", "Replaced", key="Z", group="View"), replace=True)
        self.assertEqual(PL.by_key("Z").title, "Replaced")

    def test_search_ranks_title_prefix_first_and_matches_letters_in_order(self):
        PL.register(PL.Entry("x.alpha", "Park it", group="View", hint="with a condition"))
        PL.register(PL.Entry("x.beta", "Add a ticket", group="View"))
        self.assertEqual(PL.search("add", items=PL.entries("View"))[0].name, "x.beta")
        self.assertEqual([e.name for e in PL.search("adtk", items=PL.entries("View"))], ["x.beta"])
        self.assertEqual([e.name for e in PL.search("condition", items=PL.entries("View"))], ["x.alpha"])
        self.assertEqual(PL.search("zzz", items=PL.entries("View")), [])

    def test_a_ticket_entry_is_hidden_without_a_ticket_and_when_decides(self):
        e = PL.register(PL.Entry("x.t", "Only blocked", group="Ticket", ticket=True,
                                 when=lambda t: t["status"] == "blocked"))
        self.assertNotIn(e, PL.search("", None))
        self.assertNotIn(e, PL.search("", {"status": "new"}))
        self.assertIn(e, PL.search("", {"status": "blocked"}))

    def test_providers_add_entries_and_a_broken_one_is_skipped(self):
        PL.provide(lambda: [PL.Entry("x.made", "Made fresh", group="Settings")])
        PL.provide(lambda: 1 / 0)
        self.assertEqual(PL.get("x.made").title, "Made fresh")

    def test_overlay_lists_keys_by_group_and_counts_palette_only_entries(self):
        PL.register(PL.Entry("x.k", "Keyed", key="K", group="View"))
        PL.register(PL.Entry("x.p", "Palette only", group="View"))
        lines = PL.help_lines([("q", "close")])
        self.assertIn("  K  Keyed", lines)
        self.assertIn("  q  close", lines)
        self.assertTrue(any("more in the palette" in x for x in lines))

    def test_key_labels(self):
        self.assertEqual(PL.key_label("\x10"), "Ctrl-P")
        self.assertEqual(PL.key_label("\r"), "Enter")
        self.assertEqual(PL.key_label("n"), "n")
