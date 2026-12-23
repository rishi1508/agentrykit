"""A Claude chat used for ages becomes the project's assistant (`ak lead adopt`), linked on every
account, and in 47 mode the assistant changes any setting for the owner (but never 47 mode itself)."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import adopt as AD
from agentrykit import config as C
from agentrykit import owner, ownerstate, settings
from agentrykit import share
from c_helpers import TempRepo

SID = "11111111-2222-3333-4444-555555555555"
NEW = "66666666-7777-8888-9999-000000000000"


class AdoptTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        t = Path(self.tmp.name)
        self.root = t / "proj"
        self.root.mkdir()
        self.state = t / "state"
        self.accts = [t / ".claude"]
        self.accts[0].mkdir()
        old = self.accts[0] / "projects" / share.project_dir(t / "elsewhere") / f"{SID}.jsonl"   # another folder
        old.parent.mkdir(parents=True)
        old.write_text(json.dumps({"type": "user", "message": {"content": "build the billing page"}}) + "\n")
        (old.with_suffix("")).mkdir()                                                           # its subagents
        mine = share.transcript(self.accts[0], self.root, NEW)
        mine.parent.mkdir(parents=True)
        mine.write_text("{}\n")
        share.chat_file(self.state, "assistant").parent.mkdir(parents=True)
        share.chat_file(self.state, "assistant").write_text(NEW + "\n")

    def test_the_old_chat_becomes_the_assistant(self):
        got = AD.adopt(self.root, self.state, self.accts, "assistant", SID, is_claude=lambda p: True)
        self.assertEqual(share.chat_file(self.state, "assistant").read_text().strip(), SID)
        self.assertEqual(got["previous"], NEW)
        self.assertEqual(Path(got["backup"]).read_text().strip(), NEW)        # the fresh chat is kept, not lost
        self.assertTrue(share.transcript(self.accts[0], self.root, SID).with_suffix("").exists())
        self.assertEqual(share.session_args(self.state, {"claude": {"config_dir": str(self.accts[0])}},
                                            "assistant", "", self.root,
                                            {"CLAUDE_CONFIG_DIR": str(self.accts[0]), "HOME": self.tmp.name}),
                         ["--resume", SID])

    def test_an_open_chat_is_refused(self):
        with mock.patch.object(share, "open_elsewhere", return_value=(123, self.accts[0])):
            with self.assertRaises(AD.AdoptError) as e:
                AD.adopt(self.root, self.state, self.accts, "assistant", SID)
        self.assertIn("/exit", str(e.exception))
        self.assertEqual(share.chat_file(self.state, "assistant").read_text().strip(), NEW)

    def test_unknown_chat_is_refused(self):
        with self.assertRaises(AD.AdoptError):
            AD.adopt(self.root, self.state, self.accts, "assistant", "99999999-2222-3333-4444-555555555555")

    def test_list_shows_this_projects_chats_but_not_the_kits_own(self):
        AD.adopt(self.root, self.state, self.accts, "assistant", SID, is_claude=lambda p: True)
        other = share.transcript(self.accts[0], self.root, "aaaaaaaa-2222-3333-4444-555555555555")
        other.write_text(json.dumps({"type": "user", "message": {"content": [{"type": "text", "text": "fix login"}]}}))
        rows = AD.candidates(self.root, self.accts, self.state)
        self.assertEqual([r["id"] for r in rows], ["aaaaaaaa-2222-3333-4444-555555555555"])
        self.assertEqual(rows[0]["title"], "fix login")

    def test_catch_up_holds_the_latest_talk_without_tool_calls(self):
        f = Path(self.tmp.name) / "other.jsonl"
        rows = [{"type": "user", "message": {"content": "old ask"}, "timestamp": "2026-12-01T10:00:00Z"},
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash"}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "content": "x"}]}},
                {"type": "assistant", "message": {"content": [{"type": "text", "text": "done the old ask"}]}},
                {"type": "user", "message": {"content": "<command-name>/x</command-name>"}},
                {"type": "user", "message": {"content": "new ask"}, "timestamp": "2026-12-02T10:00:00Z"}]
        f.write_text("".join(json.dumps(r) + "\n" for r in rows))
        out = AD.catch_up(self.state, "assistant", [("webshop's assistant", f)])
        text = out.read_text()
        self.assertIn("## webshop's assistant", text)
        self.assertLess(text.index("old ask"), text.index("done the old ask"))
        self.assertLess(text.index("done the old ask"), text.index("new ask"))
        self.assertNotIn("command-name", text)
        self.assertNotIn("tool_result", text)
        self.assertIn(str(out), AD.message("proj", "assistant", out))
        self.assertIsNone(AD.catch_up(self.state, "assistant", []))


class SettingsIn47Test(unittest.TestCase):
    def setUp(self):
        self.r = TempRepo('[roles.assistant]\nkind = "solo"\n')
        self.addCleanup(self.r.cleanup)
        self.root = self.r.root

    def chat(self, role):
        return mock.patch.multiple("agentrykit.owner", chat_role=mock.Mock(return_value=role),
                                   top_chat_role=mock.Mock(return_value=role if role in ("assistant", "lead") else None))

    def test_assistant_in_47_changes_owner_keys_and_turns_47_off_never_on(self):
        ownerstate.set_mode47(self.root, True)
        with self.chat("assistant"):
            C.set_key(self.root, "merge.push", "true")
            self.assertIs(C.load(self.root).data["merge"]["push"], True)
            with self.assertRaises(C.ConfigError):
                C.set_key(self.root, "launch.mode47", "true")
            C.set_key(self.root, "launch.mode47", "false")
        self.assertFalse(owner.in_47(self.root))

    def test_outside_47_or_for_a_worker_it_stays_the_owners(self):
        with self.chat("assistant"):
            with self.assertRaises(C.ConfigError):
                C.set_key(self.root, "merge.push", "true")
        ownerstate.set_mode47(self.root, True)
        with self.chat("developer"):
            with self.assertRaises(C.ConfigError):
                C.set_key(self.root, "merge.push", "true")
        self.assertTrue(settings.human_only("merge.push"))


if __name__ == "__main__":
    unittest.main()
