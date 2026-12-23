"""Another setup's solo chats become the roles' own chats, and the role's start resumes that same chat
in place."""
import shutil
import unittest
from pathlib import Path

from agentrykit import launch as L
from agentrykit import share as S
from test_share import Base, cfg

MGR = "7fed1cbc-eb4e-4ff5-96eb-50300000bde4"
AST = "af03c5ed-8d19-49fe-a1cf-488d5bd96d3b"
FILE = f"# role  session-id\nassistant {AST}\nmanager {MGR}\n\n"


class ImportTest(Base):
    def run_import(self, text=FILE, **kw):
        return S.import_chats(self.state, [self.a], self.root, text, mapping={"manager": "lead"}, **kw)

    def test_parse(self):
        self.assertEqual(S.parse_chats(FILE), [("assistant", AST), ("manager", MGR)])
        for bad in ("manager", "manager not-a-uuid", f"a b {MGR}"):
            with self.assertRaises(ValueError):
                S.parse_chats(bad)

    def test_ids_become_the_roles_chats(self):
        self.chat(self.a, "m\n", sid=MGR)
        self.chat(self.a, "a\n", sid=AST)
        rep = self.run_import()
        self.assertEqual(S.chat_file(self.state, "lead").read_text().strip(), MGR)
        self.assertEqual(S.chat_file(self.state, "assistant").read_text().strip(), AST)
        self.assertEqual([r["result"] for r in rep["chats"]], ["added", "added"])
        self.assertEqual(S.transcript(self.a, self.root, MGR).read_text(), "m\n")   # content kept byte for byte
        self.assertEqual([r["result"] for r in self.run_import()["chats"]], ["unchanged", "unchanged"])

    def test_start_resumes_the_imported_chat_in_place(self):
        self.chat(self.a, sid=MGR)
        self.chat(self.a, sid=AST)
        self.run_import()
        c = cfg(claude={"config_dir": str(self.a)}, roles={"assistant": {"kind": "solo"}})
        env = {"PATH": "/usr/bin", "HOME": str(self.a.parent), "CLAUDE_CONFIG_DIR": "/x"}
        for role, sid in (("lead", MGR), ("assistant", AST)):
            argv = L.build_command(self.root, c, self.state, role, base_env=env, chat=True)[0]
            self.assertEqual(argv[argv.index("--resume") + 1], sid)
            self.assertNotIn("--session-id", argv)

    def test_dry_run_writes_nothing(self):
        self.chat(self.a, sid=MGR)
        rep = self.run_import(f"manager {MGR}\n", dry_run=True)
        self.assertEqual(rep["chats"][0]["result"], "added")
        self.assertFalse(S.chat_file(self.state, "lead").exists())

    def test_missing_transcript_is_rejected_and_writes_nothing(self):
        rep = self.run_import(f"manager {MGR}\n")
        self.assertEqual(rep["rejected"], ["lead"])
        self.assertFalse(S.chat_file(self.state, "lead").exists())

    def test_a_different_held_id_is_a_conflict_unless_forced(self):
        self.chat(self.a, sid=MGR)
        S.chat_file(self.state, "lead").parent.mkdir(parents=True)
        S.chat_file(self.state, "lead").write_text(AST + "\n")
        rep = self.run_import(f"manager {MGR}\n")
        self.assertEqual(rep["conflicts"], ["lead"])
        self.assertEqual(S.chat_file(self.state, "lead").read_text().strip(), AST)
        rep = self.run_import(f"manager {MGR}\n", force=True)
        self.assertEqual(rep["chats"][0]["result"], f"replaced {AST}")
        self.assertEqual(S.chat_file(self.state, "lead").read_text().strip(), MGR)


if __name__ == "__main__":
    unittest.main()
