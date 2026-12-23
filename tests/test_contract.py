"""One config reader, one schema, one place that computes state paths."""
import re
import unittest
from pathlib import Path

from agentrykit import config as C

PKG = Path(__file__).resolve().parent.parent / "agentrykit"

# Modules that still compute a state path themselves. This list may only shrink (
# B and C move to util.state_dir); remove a name the moment its module is clean.
STATE_PATH_OFFENDERS = {"_ccommon.py", "guard.py"}   # guard.py runs under python -I and imports nothing of ours; test_guard_bypass checks it agrees with web.owner_dir()


def sources():
    return sorted(p for p in PKG.rglob("*.py"))


class ContractTest(unittest.TestCase):
    def test_every_cfg_get_literal_is_a_schema_key(self):
        pat = re.compile(r"""\b(?:cfg|config|self\.cfg|c|conf)\.get\(\s*["']([a-z_]+\.[a-z_.<>*-]+)["']""")
        missing = []
        for p in sources():
            for key in pat.findall(p.read_text()):
                if C.field_for(key) is None and not key.startswith("roles."):
                    missing.append(f"{p.name}: {key}")
                if key.startswith("roles.") and key.count(".") == 2 and key.split(".")[2] not in C.ROLE_SCHEMA:
                    missing.append(f"{p.name}: {key}")
        self.assertEqual(missing, [], "add these keys to config.SCHEMA (or fix the name)")

    def test_only_util_computes_state_paths(self):
        bad = re.compile(r"XDG_STATE_HOME|\.local/state|\"\.local\",\s*\"state\"|'\.local',\s*'state'")
        found = {p.name for p in sources() if p.name != "util.py" and bad.search(p.read_text())}
        self.assertLessEqual(found, STATE_PATH_OFFENDERS,
                             "only util.state_dir() may compute a state path")
        cleaned = STATE_PATH_OFFENDERS - found
        self.assertFalse(cleaned, f"{sorted(cleaned)} no longer compute a state path: drop them from "
                                  "STATE_PATH_OFFENDERS so the list only shrinks")

    def test_one_state_env_name(self):
        old = [p.name for p in sources() if re.search(r"AGENTRYKIT_STATE\b(?!_DIR)", p.read_text())]
        self.assertLessEqual(set(old), {"_ccommon.py", "guard.py", "launch.py", "board.py"},
                             "use AGENTRYKIT_STATE_DIR only")

    def test_plan_keys_exist(self):
        for k in ("commands.pre_gate", "commands.gate_verified", "limits.review_backlog_max",
                  "limits.max_restarts", "limits.browser_slots", "worktree.dir", "worktree.prune_idle_hours",
                  "watch.tick_seconds", "watch.no_merge_hours", "watch.stalled_minutes", "tokens.prices",
                  "init.verify_timeout_min", "launch.permission_mode", "roles.developer.merges"):
            self.assertIsNotNone(C.field_for(k), k)
        cfg = C.load(Path("/nonexistent-agentrykit-root"))
        self.assertTrue(cfg.get("roles.developer.merges"))
        self.assertFalse(cfg.get("roles.reviewer.merges"))
        self.assertEqual(cfg.get("limits.review_backlog_max"), 6)

    def test_renamed_keys_still_read(self):
        raw = {"launch": {"permissions": "acceptEdits"}, "roles": {"developer": {"gated": False}}}
        cfg = C.Config(data=C._deep_merge(C.default_tree(roles=()), C._migrate(raw)), raw=raw)
        self.assertEqual(cfg.get("launch.permission_mode"), "acceptEdits")
        self.assertFalse(cfg.role("developer")["merges"])
        _, warnings = C.validate(cfg)
        self.assertTrue(any("permission_mode" in w for w in warnings), warnings)

    def test_tree_is_a_copy(self):
        cfg = C.load(Path("/nonexistent-agentrykit-root"))
        t = cfg.tree()
        t["commands"]["gate"] = "changed"
        self.assertEqual(cfg.get("commands.gate"), "")


if __name__ == "__main__":
    unittest.main()
