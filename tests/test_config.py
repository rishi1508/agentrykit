import contextlib
import io
import os
import tempfile
import tomllib
import unittest
from pathlib import Path

from agentrykit import config as C
from agentrykit import logins
from agentrykit import util
from agentrykit.cli import main


@contextlib.contextmanager
def cwd(p):
    old = os.getcwd()
    os.chdir(p)
    try:
        yield
    finally:
        os.chdir(old)


def run_cli(*argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = main(list(argv))
    return rc, out.getvalue(), err.getvalue()


class ConfigTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / ".agentrykit").mkdir()
        os.environ["AGENTRYKIT_STATE_DIR"] = str(self.root / "state")

    def tearDown(self):
        os.environ.pop("AGENTRYKIT_STATE_DIR", None)
        self.tmp.cleanup()

    def write(self, tree):
        C.save(self.root, tree)

    def test_default_tree_roundtrips_and_validates(self):
        tree = C.default_tree()
        text = C.dumps(tree)
        back = tomllib.loads(text)
        self.assertEqual(back, tree)
        errs, warns = C.validate(back)
        self.assertEqual(errs, [])
        self.assertEqual(warns, [])

    def test_writer_escapes(self):
        tree = C.default_tree()
        tree["commands"]["gate"] = 'npm test -- --grep "a\\b" && echo \'ok\'\n'
        tree["guard"]["extra_deny"] = ["rm\\s+-rf", "ü"]
        back = tomllib.loads(C.dumps(tree))
        self.assertEqual(back["commands"]["gate"], tree["commands"]["gate"])
        self.assertEqual(back["guard"]["extra_deny"], tree["guard"]["extra_deny"])

    def test_load_fills_defaults_and_roles(self):
        self.write({"project": {"name": "acme-app"}})
        cfg = C.load(self.root)
        self.assertEqual(cfg.get("project.name"), "acme-app")
        self.assertEqual(cfg.get("commands.gate_timeout_min"), 60)
        self.assertEqual(set(cfg.roles()), {"assistant", "developer", "reviewer"})   # solo: the top chat
        self.assertEqual(cfg.role("assistant")["kind"], "solo")
        self.assertEqual(cfg.role("developer")["cap"], 2)
        self.assertEqual(cfg.role("developer")["model"], "opus")
        self.assertEqual(cfg.role("developer")["effort"], "medium")
        self.assertTrue(cfg.needs_approval("push"))
        with self.assertRaises(KeyError):
            cfg.get("nope.nothing")
        self.assertIsNone(cfg.get("nope.nothing", None))

    def test_role_model_override_and_explicit_roles(self):
        self.write({"roles": {"developer": {"model": "sonnet"}, "qa": {"cap": 1}}, "lead": {"mode": "none"}})
        cfg = C.load(self.root)
        self.assertEqual(set(cfg.roles()), {"developer", "qa"})
        self.assertEqual(cfg.role("developer")["model"], "sonnet")
        self.assertEqual(cfg.role("developer")["cap"], 2)
        self.assertEqual(cfg.get("roles.developer.autocompact"), "150k")
        with self.assertRaises(C.ConfigError):
            cfg.role("lead")

    def test_a_value_that_was_already_wrong_blocks_no_other_key(self):
        self.write({"commands": {"main_check_every": 1000}})
        C.set_key(self.root, "commands.night_run", "false")
        self.assertIs(C.load(self.root).get("commands.night_run"), False)
        with self.assertRaises(C.ConfigError):
            C.set_key(self.root, "commands.main_check_every", "2000")

    def test_validate_errors(self):
        tree = C.default_tree()
        tree["limits"]["max_chats"] = 0
        tree["models"]["effort"] = "huge"
        tree["schedule"]["quiet_hours"] = "10pm-7am"
        tree["roles"]["developer"]["autocompact"] = "lots"
        tree["approvals"]["push"] = "yes"
        tree["bogus"] = {"x": 1}
        tree["project"]["typo"] = 1
        errs, warns = C.validate(tree)
        joined = "\n".join(errs)
        for k in ("limits.max_chats", "models.effort", "schedule.quiet_hours",
                  "roles.developer.autocompact", "approvals.push"):
            self.assertIn(k, joined)
        self.assertIn("unknown section [bogus]", warns)
        self.assertIn("unknown key project.typo", warns)

    def test_lead_chat_needs_lead_role(self):
        errs, _ = C.validate({"roles": {"developer": {}}})
        self.assertTrue(any("lead.mode" in e for e in errs))
        errs, _ = C.validate({"roles": {"developer": {}}, "lead": {"mode": "none"}})
        self.assertEqual(errs, [])

    def test_parse_value(self):
        self.assertIs(C.parse_value("approvals.push", "off"), False)
        self.assertEqual(C.parse_value("limits.max_chats", "3"), 3)
        self.assertEqual(C.parse_value("limits.mem_floor_gb", "2.5"), 2.5)
        self.assertEqual(C.parse_value("guard.force_push_refs", "a, b"), ["a", "b"])
        self.assertEqual(C.parse_value("guard.force_push_refs", '["x"]'), ["x"])
        self.assertEqual(C.parse_value("roles.qa.mcp", "a,b"), ["a", "b"])
        with self.assertRaises(C.ConfigError):
            C.parse_value("limits.max_chats", "three")

    def test_set_key_validates_and_keeps_file(self):
        self.write(C.default_tree())
        C.set_key(self.root, "limits.max_chats", "6")
        self.assertEqual(C.load(self.root).get("limits.max_chats"), 6)
        with self.assertRaises(C.ConfigError):
            C.set_key(self.root, "limits.max_chats", "0")
        with self.assertRaises(C.ConfigError):
            C.set_key(self.root, "limits.max_chatz", "3")
        self.assertEqual(C.load(self.root).get("limits.max_chats"), 6)
        C.set_key(self.root, "roles.ops.kind", "team")
        self.assertIn("ops", C.load(self.root).roles())
        self.assertTrue(C.unset_key(self.root, "limits.max_chats"))
        self.assertEqual(C.load(self.root).get("limits.max_chats"), 16)    # the default
        self.assertFalse(C.unset_key(self.root, "limits.max_chats"))

    def test_set_key_refuses_unknown_model(self):
        self.write(C.default_tree())
        for good in ("opus", "sonnet", "fable", "haiku", "default", "opus[1m]", "claude-sonnet-4-5"):
            C.set_key(self.root, "models.default", good)
            self.assertEqual(C.load(self.root).get("models.default"), good)
        C.set_key(self.root, "roles.developer.model", "haiku")
        C.set_key(self.root, "roles.developer.model", "")
        for key in ("models.default", "models.subagent_model", "models.clear_ticket_model", "roles.developer.model"):
            with self.assertRaises(C.ConfigError) as cm:
                C.set_key(self.root, key, "banana")
            self.assertIn("not a model name", str(cm.exception))
            self.assertIn("opus, sonnet, fable, haiku, default", str(cm.exception))
        self.assertEqual(C.load(self.root).get("models.default"), "claude-sonnet-4-5")

    def test_load_missing_and_broken(self):
        with self.assertRaises(C.ConfigError):
            C.load(self.root, required=True)
        cfg = C.load(self.root)                      # never raises for a missing file
        self.assertEqual((cfg.get("project.main_branch"), cfg.raw), ("main", {}))
        (self.root / ".agentrykit" / "config.toml").write_text("[project\n")
        with self.assertRaises(C.ConfigError):
            C.load(self.root)

    def test_cli(self):
        self.write(C.default_tree())
        with cwd(self.root):
            rc, out, _ = run_cli("config", "get", "project.main_branch")
            self.assertEqual((rc, out.strip()), (0, "main"))
            rc, out, _ = run_cli("config", "set", "commands.gate", "make check")
            self.assertEqual(rc, 0)
            rc, out, _ = run_cli("config", "get", "commands.gate")
            self.assertEqual(out.strip(), "make check")
            rc, _, err = run_cli("config", "set", "models.effort", "huge")
            self.assertEqual(rc, 2)
            self.assertIn("models.effort", err)
            rc, out, _ = run_cli("config", "keys")
            self.assertIn("budget.start_tokens_max", out)
            self.assertIn("roles.<name>.autocompact", out)
            rc, out, _ = run_cli("config", "show", "--json")
            self.assertIn('"developer"', out)
            self.assertEqual(run_cli("config", "validate")[0], 0)
            rc, out, _ = run_cli("config", "get", "nope.x")
            self.assertEqual(rc, 2)

    def test_launch_tools_keys(self):
        cfg = C.load(self.root)
        self.assertIn("Bash", cfg.get("launch.tools"))
        self.assertTrue(cfg.get("launch.pretrust"))
        self.assertEqual(cfg.role("developer")["tools"], "")
        self.assertEqual(C.parse_value("roles.developer.tools", "Bash,Read"), "Bash,Read")
        self.assertEqual(C.parse_value("roles.developer.tools", '["Bash", "Read"]'), ["Bash", "Read"])
        for ok in ("Bash,Read", ["Bash", "Read"]):
            errs, _ = C.validate({"lead": {"mode": "none"}, "roles": {"developer": {"tools": ok}}})
            self.assertEqual(errs, [], ok)
        errs, _ = C.validate({"lead": {"mode": "none"}, "roles": {"developer": {"tools": [1]}}})
        self.assertTrue(errs)


class KeysReadAreRegisteredTest(unittest.TestCase):
    """Every config key the code reads is in `ak config keys` (SCHEMA), with help and a default."""
    # Words that look like "section.key" but are not config keys, and older names read only as fallbacks.
    NOT_KEYS = {"cloud.toml", "guard.py", "mcp.json", "watch.alert", "watch.log", "watch.out",
                "reap.at", "reap.json", "reap.log", "sweep.at",   # state files
                "reap.dry", "reap.now", "reap.toggle", "sweep.dry", "sweep.now", "sweep.drift", "sweep.live",
                "sweep.toggle",                 # palette entry names
                "project.root",                 # set by the loader, never by the person
                "launch.permissions",           # the pre-rename name `ak config migrate` rewrites
                "project.subagents_per_ticket", # a role's limits table, not [project]
                "models.ap", "models.day", "models.h", "models.m", "models.mon",   # regex groups in dispatch
                "launch.get", "launch.create", "launch.attach", "board.read", "board.write", "merge.request",
                "merge.status", "approvals.read",   # akd protocol op names
                "channel.jsonl",                # the channel's log file name
                "guard.release_blocked",        # the guard's event kind for a blocked release attempt
                "guard.heavy_ok",               # the guard's event kind for a heavy run let through with a reason
                "dispatch.lock", "dispatch.log",   # dispatch's own lock and log files
                "usage.input_tokens", "usage.output_tokens", "usage.cache_creation_input_tokens",
                "usage.cache_read_input_tokens"}   # transcript JSON fields
    OLDER = {"budget.daily_usd": "budget.daily_usd_max", "watcher.interval_sec": "watch.tick_seconds",
             "watcher.no_merge_hours": "watch.no_merge_hours", "watcher.gate_fail_streak": "watch.gate_fail_streak",
             "watcher.stuck_ticket_hours": "watch.stalled_minutes",
             "watcher.daily_line_hour": "watch.daily_line_hour", "limits.slots_browser": "limits.browser_slots"}

    def keys_read(self) -> dict:
        import re
        from agentrykit import _ccommon as CC
        from agentrykit import slots
        secs = {k.split(".")[0] for k in C.SCHEMA} | {"watcher"}
        found: dict = {}
        for sec, body in CC.DEFAULTS.items():
            for k in body:
                found.setdefault(f"{sec}.{k}", "_ccommon.DEFAULTS")
        for kind in slots.KINDS:                                   # f"limits.{kind}_slots" and _max_hold_min
            for k in (f"limits.{kind}_slots", f"limits.{kind}_max_hold_min"):
                found.setdefault(k, "slots.py")
        q = "[\"']"
        pkg = Path(C.__file__).parent
        for f in sorted(pkg.rglob("*.py")):
            t = f.read_text()
            for m in re.finditer(rf"{q}([a-z_]+)\.([a-z_]+){q}", t):
                found.setdefault(f"{m[1]}.{m[2]}", f.name)
            # sec = cfg.get("sec") or {} ... sec.get("key")
            for m in re.finditer(rf"(\w+)\s*=\s*\(?\s*\w+(?:\.get\(\s*{q}([a-z_]+){q}[^)]*\)|\[{q}([a-z_]+){q}\])", t):
                var, sec = m[1], m[2] or m[3]
                if sec in secs:
                    for m2 in re.finditer(rf"\b{var}(?:\.get\(\s*|\[\s*){q}([a-z_]+){q}", t):
                        found.setdefault(f"{sec}.{m2[1]}", f.name)
        return {k: w for k, w in found.items() if k.split(".")[0] in secs}

    def test_every_key_read_is_registered(self):
        missing = {k: w for k, w in self.keys_read().items()
                   if k not in C.SCHEMA and k not in self.NOT_KEYS and k not in self.OLDER and k != logins.get().limits_file}
        missing = {k: v for k, v in missing.items() if k not in C.PROFILE_ONLY}
        self.assertEqual(missing, {}, "register these in config.SCHEMA (then run tools/gen_docs.py)")
        for old, new in self.OLDER.items():
            self.assertIn(new, C.SCHEMA, old)
        for k, f in C.SCHEMA.items():
            self.assertTrue(f.help.strip(), k)


if __name__ == "__main__":
    unittest.main()
