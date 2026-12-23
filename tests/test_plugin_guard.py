"""Guard rules from installed plugins: read from the registry only, never loosening
push/tag/deploy/release/money/delete/secrets."""
import json
import os
import shutil
import unittest

from agentrykit import guard
from agentrykit import plugin_api as PA
from plugin_helpers import PluginEnv


class PluginGuardTest(unittest.TestCase):
    def setUp(self):
        self.env = PluginEnv()
        self.root = self.env.root

    def tearDown(self):
        self.env.cleanup()

    def bash(self, cmd):
        return guard.decide({"tool_name": "Bash", "cwd": str(self.root), "tool_input": {"command": cmd}})

    def write(self, path):
        return guard.decide({"tool_name": "Write", "cwd": str(self.root), "tool_input": {"file_path": str(path)}})

    def test_agents_cannot_manage_plugins(self):
        for cmd in ("ak plugin add ./x", "ak plugin enable echo", "ak plugin remove echo", "ak plugin config echo set pick /a", "python3 -m agentrykit plugin add x"):
            self.assertIsNotNone(self.bash(cmd), cmd)
        self.assertIsNone(self.bash("ak plugin list"))
        self.assertIsNone(self.bash("ak plugin disable echo"))   # turning one off is always fine

    def test_deny_rule_from_registry(self):
        self.env.install("sample")
        why = self.bash("ak sample arm")
        self.assertIn("plugin sample", why or "")
        self.assertIsNone(self.bash("ak sample hello"))

    def test_messages_allow_needs_full_segment(self):
        self.assertIsNotNone(self.bash("gh issue comment 12 --body-file out.md"))
        self.env.install("sample")
        self.assertIsNone(self.bash("gh issue comment 12 --body-file out.md"))
        self.assertIsNotNone(self.bash("gh issue comment 12 --body-file out.md --repo other/x"))
        self.assertIsNotNone(self.bash("gh issue comment 12 --body-file $(cat x)"))

    def test_allowed_segment_never_carries_a_push(self):
        self.env.install("sample")
        self.assertIsNotNone(self.bash("gh issue comment 12 --body-file out.md && git push origin main"))
        self.assertIsNotNone(self.bash("gh issue comment 12 --body-file out.md; gh pr comment 3 -b hi"))

    def test_rules_come_from_registry_not_manifest(self):
        self.env.install("sample", guard_allow=[])
        # the installed manifest still lists the allow rule; only the registry counts
        self.assertIsNotNone(self.bash("gh issue comment 12 --body-file out.md"))

    def test_other_project_rules_do_not_apply(self):
        self.env.install("sample", projects=["elsewhere-00000000"])
        self.assertIsNone(self.bash("ak sample arm"))
        self.assertIsNotNone(self.bash("gh issue comment 12 --body-file out.md"))

    def test_never_relaxable_and_too_wide_rules_refused(self):
        self.env.install("greedy", projects=["*"])
        pol = guard.plugin_policy(self.root)
        self.assertEqual(pol["plugin_allow"], [])
        self.assertIsNotNone(self.bash("git push origin main"))
        self.assertIsNotNone(self.bash("gh pr comment 3 -b hi"))
        for rule in ({"relaxes": k, "pattern": "^x$"} for k in
                     ("push", "tag", "deploy", "release", "money", "delete_data", "secrets")):
            self.assertIsNotNone(guard.check_allow_rule(rule), rule)
        self.assertIsNone(guard.check_allow_rule({"relaxes": "messages", "pattern": r"^gh issue comment \d+ --body-file \S+$"}))

    def test_broken_registry_never_loosens(self):
        self.env.install("sample")
        PA.registry_path().write_text("{not json")
        self.assertIsNotNone(self.bash("gh issue comment 12 --body-file out.md"))
        self.assertIn("unreadable", self.bash("ak sample hello") or "")
        self.assertIsNone(self.bash("ak doctor"))

    def test_plugin_files_are_protected(self):
        self.env.install("sample")
        cfgp = self.env.write_config("sample", "bonus = 0\n")
        from agentrykit import util
        for p in (PA.registry_path(), util.plugins_dir() / "sample" / "sample_plugin.py", cfgp):
            self.assertIsNotNone(self.write(p), p)
        self.assertIsNotNone(self.bash(f"echo x > {cfgp}"))
        self.assertIsNotNone(self.bash(f"rm -rf {util.plugins_dir() / 'sample'}"))

    def test_settings_grant_covers_only_own_config(self):
        self.env.install("sample", guard_allow=[{"relaxes": "settings", "pattern": r"^tee \S+/sample\.toml$", "why": "own"}])
        from agentrykit import util
        own, other = util.plugin_config_path("sample"), util.plugin_config_path("brittle")
        own.parent.mkdir(parents=True, exist_ok=True)
        self.assertIsNone(self.bash(f"tee {own}"))
        self.assertIsNotNone(self.bash(f"tee {other}"))
        self.assertIsNotNone(self.bash(f"tee {PA.registry_path()}"))

    def test_no_registry_is_unchanged(self):
        self.assertEqual(guard.plugin_policy(self.root), {"plugin_deny": [], "plugin_allow": [], "plugin_broken": []})
        self.assertIsNone(self.bash("ak sample arm"))

    def test_guard_project_id_matches_kit(self):
        self.assertEqual(guard.project_id(self.root), PA.project_id(self.root))


if __name__ == "__main__":
    unittest.main()
