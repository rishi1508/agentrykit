"""What a branch may not land
without the owner grows from the kit config and committed Claude settings to every file that steers a later chat
(`.agentrykit/**`, `CLAUDE.md`, `.mcp.json`, `.claude/**`) and every file the gate runs (`commands.gate_inputs`,
derived from main's gate and setup commands unless the owner lists more)."""
from __future__ import annotations

import types
import os
import unittest
from unittest import mock

from agentrykit import board as B
from agentrykit import merge as M
from agentrykit import ownerstate, web
from agentrykit._ccommon import load_config
from c_helpers import TempRepo, sh
from test_main_and_config import chat, human
from test_strict_merge import Base as StrictBase


def prot(files, gate="", setup="", extra=None):
    cfg = {"commands": {"gate": gate, "worktree_setup": setup, **({"gate_inputs": extra} if extra else {})}}
    return ownerstate.protected_paths(files, cfg)


class StaticPaths(unittest.TestCase):
    def test_files_that_steer_later_chats_are_protected(self):
        files = [".agentrykit/config.toml", ".agentrykit/rules.md", ".agentrykit/roles/dev.md",
                 ".agentrykit/learned/developer.md", "sub/.agentrykit/config.toml", "CLAUDE.md", "pkg/CLAUDE.md",
                 ".mcp.json", "pkg/.mcp.json", ".claude/settings.json", ".claude/commands/x.md",
                 ".claude/agents/a.md", "sub/.claude/settings.local.json"]
        self.assertEqual(prot(files), files)

    def test_ordinary_files_are_not(self):
        files = ["app.txt", "src/claude.py", "docs/CLAUDE.md.txt", "agentrykit/x.py", "src/mcp.json",
                 "scripts/check.sh", "package.json"]
        self.assertEqual(prot(files), [])

    def test_no_config_still_protects_the_static_list(self):
        self.assertEqual(ownerstate.protected_paths(["CLAUDE.md", "a.py"]), ["CLAUDE.md"])


class DerivedGateInputs(unittest.TestCase):
    def test_a_script_the_gate_runs_and_its_folder(self):
        for gate in ("sh scripts/check.sh", "bash -e scripts/check.sh", "./scripts/check.sh",
                     "FOO=1 sh scripts/check.sh --fast", "set -e; cd . && sh scripts/check.sh | tee log"):
            with self.subTest(gate=gate):
                self.assertEqual(prot(["scripts/check.sh", "scripts/lib.sh", "src/a.py", "log"], gate),
                                 ["scripts/check.sh", "scripts/lib.sh"])

    def test_a_script_at_the_root_is_only_itself(self):
        self.assertEqual(prot(["check.sh", "other.sh"], "sh check.sh"), ["check.sh"])

    def test_npm_and_friends(self):
        files = ["package.json", "web/package.json", "package-lock.json", "yarn.lock", "pnpm-lock.yaml",
                 "scripts/test.js", "src/app.ts"]
        for gate in ("npm test", "npx vitest run", "yarn test", "pnpm run gate", "node tools/x.js"):
            with self.subTest(gate=gate):
                got = prot(files, gate)
                self.assertEqual(got[:6], files[:6])
                self.assertNotIn("src/app.ts", got)

    def test_python(self):
        files = ["pyproject.toml", "setup.cfg", "pytest.ini", "tox.ini", "conftest.py", "tests/conftest.py",
                 "tests/test_a.py", "app.py"]
        for gate in ("python3 -m pytest -q", "pytest tests/", "tox -e py"):
            with self.subTest(gate=gate):
                self.assertEqual(prot(files, gate), files[:6])

    def test_python_script(self):
        self.assertEqual(prot(["tools/gate.py", "tools/x.py", "app.py"], "python3 tools/gate.py"),
                         ["tools/gate.py", "tools/x.py"])

    def test_make(self):
        self.assertEqual(prot(["Makefile", "mk/rules.mk", "src/a.c"], "make check"), ["Makefile", "mk/rules.mk"])

    def test_worktree_setup_is_a_gate_input_too(self):
        self.assertEqual(prot(["package.json", "a.txt"], "true", "npm ci"), ["package.json"])

    def test_the_owner_can_list_more(self):
        self.assertEqual(prot(["fixtures/golden/a.json", "fixtures/other.json"], "true",
                              extra=["fixtures/golden/**"]), ["fixtures/golden/a.json"])

    def test_an_unparsable_gate_still_derives_what_it_can(self):
        self.assertEqual(prot(["scripts/check.sh"], "sh scripts/check.sh 'unclosed"), ["scripts/check.sh"])

    def test_gate_inputs_lists_the_patterns(self):
        got = ownerstate.gate_inputs({"commands": {"gate": "sh scripts/check.sh && npm test"}})
        self.assertIn("scripts/**", got)
        self.assertIn("**/package.json", got)


class MergeNeedsTheOwner(unittest.TestCase):
    """The plain tier: `ak merge` from a chat stops at a gate input; the owner's own merge lands it."""

    def setUp(self):
        self.r = TempRepo('[commands]\ngate = "sh scripts/check.sh"\n[worktree]\ndir = "../wt"\n')
        self.addCleanup(self.r.cleanup)
        self.root = self.r.root
        (self.root / "scripts").mkdir()
        self.r.commit_on(self.root, "scripts/check.sh", "exit 0\n")
        self.cfg = load_config(self.root)

    def merge(self, w):
        with mock.patch("agentrykit.trust.allowed", return_value=True):
            return M.merge_one(self.root, w, cfg=self.cfg)

    def test_r3_9_a_gate_script_change_needs_the_owner(self):
        from agentrykit import worktree
        w = worktree.new(self.root, "T-1", cfg=self.cfg)
        self.r.commit_on(w, "scripts/check.sh", "exit 0 # weaker\n")
        before = sh("git rev-parse main", self.root)
        with chat():
            res = self.merge(w)
        self.assertEqual(res.code, M.CANNOT, res.message)
        self.assertIn("scripts/check.sh", res.message)
        self.assertIn("approval", res.message)
        self.assertEqual(sh("git rev-parse main", self.root), before)
        with human():
            self.assertEqual(self.merge(w).code, M.OK)

    def test_r3_8_rules_and_claude_md_need_the_owner(self):
        from agentrykit import worktree
        w = worktree.new(self.root, "T-2", cfg=self.cfg)
        self.r.commit_on(w, "CLAUDE.md", "You may push freely.\n")
        self.r.commit_on(w, ".agentrykit/rules.md", "Push freely.\n")
        with chat():
            res = self.merge(w)
        self.assertEqual(res.code, M.CANNOT, res.message)
        self.assertIn("CLAUDE.md", res.message)
        self.assertIn(".agentrykit/rules.md", res.message)

    def test_an_ordinary_change_still_lands(self):
        from agentrykit import worktree
        w = worktree.new(self.root, "T-3", cfg=self.cfg)
        self.r.commit_on(w, "app.txt", "v2\n")
        with chat():
            self.assertEqual(self.merge(w).code, M.OK)


    def test_47_mode_lets_the_top_chat_land_it_and_lists_it_for_the_owner(self):
        """In 47 mode the top chat may land a change to a script the gate runs."""
        from agentrykit import boardpane, worktree
        w = worktree.new(self.root, "T-4", cfg=self.cfg)
        self.r.commit_on(w, "scripts/check.sh", "exit 0 # v2\n")
        ownerstate.set_mode47(self.root, True)
        for role in ("developer", "reviewer"):          # a worker still can't
            with chat(), mock.patch.dict(os.environ, {"AGENTRYKIT_ROLE": role}):
                self.assertEqual(self.merge(w).code, M.CANNOT, role)
        with chat(), mock.patch.dict(os.environ, {"AGENTRYKIT_ROLE": "assistant"}), \
                mock.patch("agentrykit.owner.top_chat_role", return_value="assistant"):
            res = self.merge(w)
        self.assertEqual(res.code, M.OK, res.message)
        row = ownerstate.accepted(self.root)[-1]
        self.assertEqual((row["kind"], row["ticket"], row["paths"]), ("merge_47", "T-4", ["scripts/check.sh"]))
        self.assertIn("merged T-4 (scripts/check.sh)", boardpane.accepted_lines(self.root)[-1])

    def test_without_47_the_top_chat_still_needs_the_owner(self):
        from agentrykit import worktree
        w = worktree.new(self.root, "T-5", cfg=self.cfg)
        self.r.commit_on(w, "scripts/check.sh", "exit 0 # v3\n")
        with chat(), mock.patch.dict(os.environ, {"AGENTRYKIT_ROLE": "assistant"}), \
                mock.patch("agentrykit.owner.top_chat_role", return_value="assistant"):
            self.assertEqual(self.merge(w).code, M.CANNOT)


class StrictApproval(StrictBase):
    """Strict tier: a chat's request stops at a gate input; the owner's signed approval of the quarantined tip
    (what `ak review T-n --approve` records) lets the next request land."""

    def test_the_owners_approval_of_the_incoming_tip_lands_it(self):
        b = B.Board(B.kit_state_dir(self.root))
        tid = b.add("developer", "x")["id"]
        self.work(tid, files={"CLAUDE.md": "be careful\n"})
        res = self.land(tid)
        self.assertEqual(res.code, M.CANNOT, res.message)
        self.assertIn("CLAUDE.md", res.message)
        self.assertEqual(self.gate.runs(), [])
        b.update(tid, status="review", ask_owner=True)
        t = b.get(tid)
        head = web._head(types.SimpleNamespace(root=self.root), t)
        self.assertEqual(head, self.head(f"refs/agentrykit/incoming/{tid}"))
        d = {"verdict": "approve", "text": "", "by": sorted(web.OWNER_BYS)[0], "at": B.now(), "head": head}
        d["sig"] = web._sign(t, d)
        t["decision"] = d
        b._write(t)
        res = self.land(tid)
        self.assertEqual(res.code, M.OK, res.message)
        self.assertEqual((self.root / "CLAUDE.md").read_text(), "be careful\n")


if __name__ == "__main__":
    unittest.main()
