"""Force pushes stay blocked in 47 mode, except to guard.force_push_refs."""
import os
import unittest

from agentrykit import doctor, guard, ownerstate
from c_helpers import TempRepo

BLOCKED = (
    "git push --force origin main", "git push -f origin webshop-trunk", "git push --force-with-lease origin x",
    "git push --force-with-lease=main:abc origin main", "git push origin +main", "git push origin +HEAD:main",
    "git -C /x push --force", "cd a && git push -f", "git push -fu origin main", "git push -uf origin x",
    "git push --force-if-includes --force origin main", "git push --mirror origin", "git push --prune origin",
    "git push --delete origin main", "git push -d origin webshop-trunk", "git push origin :main",
    "git push origin --forc main", "FOO=1 git push -f origin main", "env GIT_X=1 git push -f origin main",
    "true; git push -f origin main", "ls | git push -f origin main", "(git push -f origin main)",
    "echo $(git push -f origin main)", "bash -c 'git push -f origin main'", "nohup git push -f origin main",
    "git push --force", "git push -f origin", "git push -o ci.skip -f origin main",
    "git push --force origin scratch-check main", "git push --force origin scratch-check-old",
)
ALLOWED_REFS = (
    "git push --force origin scratch-check", "git push origin +scratch-check",
    "git push -f origin HEAD:refs/heads/scratch-check", "git push origin +HEAD:scratch-check",
    "git -C /x push --force-with-lease origin scratch-check", "git push --delete origin scratch-check",
    "git push origin :refs/heads/scratch-check",
)
OPEN_IN_47 = ("git push origin feature", "git push", "git push -u origin feature", "git push origin HEAD:feature",
              "git push --force-if-includes origin feature", "git status", "rm -rf build", "pkill -f x",
              "git commit -m 'mention git push -f'", "cat ~/.aws/credentials")


class ForcePush47Test(unittest.TestCase):
    def setUp(self):
        self.r = TempRepo('[guard]\nforce_push_refs = ["scratch-check"]\n')
        self.root = self.r.root
        os.environ["AGENTRYKIT_ROLE"] = "developer"
        os.environ.pop("AGENTRYKIT_47", None)
        ownerstate.set_mode47(None, True)                  # 47 mode as the machine's default

    def tearDown(self):
        os.environ.pop("AGENTRYKIT_ROLE", None)
        self.r.cleanup()

    def decide(self, cmd, policy=None):
        return guard.decide({"tool_name": "Bash", "cwd": str(self.root), "tool_input": {"command": cmd}}, policy)

    def test_47_blocks_force_pushes_and_deletes(self):
        self.assertTrue(guard.load_policy(self.root)["mode47"])
        for cmd in BLOCKED:
            why = self.decide(cmd)
            self.assertTrue(why, cmd)
            self.assertIn("guard.force_push_refs", why)
        self.assertIn("'main'", self.decide("git push --force origin main"))

    def test_47_allows_listed_scratch_refs(self):
        for cmd in ALLOWED_REFS:
            self.assertIsNone(self.decide(cmd), cmd)

    def test_47_unlisted_by_default(self):
        policy = {**guard.load_policy(self.root), "force_push_refs": []}
        self.assertTrue(self.decide("git push --force origin scratch-check", policy))
        self.assertTrue(self.decide("git push origin +scratch-check", policy))

    def test_47_keeps_everything_else_open(self):
        for cmd in OPEN_IN_47:
            self.assertIsNone(self.decide(cmd), cmd)
        self.assertIsNone(guard.decide({"tool_name": "Write", "cwd": str(self.root),
                                        "tool_input": {"file_path": ".claude/settings.json"}}))

    def test_globs_and_full_names(self):
        policy = {**guard.load_policy(self.root), "force_push_refs": ["scratch/*", "refs/heads/tmp"]}
        self.assertIsNone(self.decide("git push -f origin scratch/a", policy))
        self.assertIsNone(self.decide("git push -f origin tmp", policy))
        self.assertTrue(self.decide("git push -f origin main", policy))

    def test_doctor_self_test_passes_in_47_with_default_config(self):
        r = TempRepo()
        try:
            self.assertTrue(guard.load_policy(r.root)["mode47"])
            self.assertIsNone(doctor._guard_self_test(guard, r.root))
        finally:
            r.cleanup()

    def test_outside_47_the_list_lifts_only_the_force_rule(self):
        policy = {**guard.load_policy(self.root), "mode47": False}
        policy["approvals"] = {**policy["approvals"], "push": False}     # the owner allowed plain pushes
        self.assertIsNone(self.decide("git push --force origin scratch-check", policy))
        self.assertIsNone(self.decide("git push origin +scratch-check", policy))
        self.assertTrue(self.decide("git push --force origin main", policy))
        self.assertTrue(self.decide("git push --force origin scratch-check main", policy))
        trusted = {**policy, "trusted": True}
        self.assertIsNone(self.decide("git push --force origin scratch-check", trusted))
        self.assertTrue(self.decide("git push --force origin main", trusted))
        pushing_is_the_owners = {**policy, "approvals": {**policy["approvals"], "push": True}}
        self.assertIn("approvals.push", self.decide("git push --force origin scratch-check", pushing_is_the_owners))
        nothing_listed = {**policy, "force_push_refs": []}
        self.assertTrue(self.decide("git push --force origin scratch-check", nothing_listed))


if __name__ == "__main__":
    unittest.main()
