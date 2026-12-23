import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import config as C
from agentrykit import doctor as D
from agentrykit import init_wizard as W
from agentrykit.detect import Found
from agentrykit import util
from agentrykit.cli import main

MACHINE = {"system.os": Found("linux", "t"), "system.cores": Found(8, "t"), "system.ram_gb": Found(32.0, "t"),
           "tools.tmux": Found("tmux 3.4", "t"), "tools.claude": Found("1.0", "t"), "tools.git": Found("git", "t")}


class DoctorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "acme"
        util.run(["git", "init", "-q", "-b", "main", str(self.root)], check=True)
        util.run(["git", "-C", str(self.root), "-c", "user.email=a@b", "-c", "user.name=a",
                  "commit", "-q", "--allow-empty", "-m", "x"], check=True)
        os.environ["AGENTRYKIT_STATE_DIR"] = str(Path(self.tmp.name) / "state")
        os.environ["AGENTRYKIT_PROFILE"] = str(Path(self.tmp.name) / "profile.toml")
        os.environ["AGENTRYKIT_ROLES_DIR"] = str(Path(self.tmp.name) / "user-roles")
        self.acct = Path(self.tmp.name) / "claude-acc"   # every chat needs a login
        self.acct.mkdir()
        W.run_init(self.root, interactive=False, out=lambda s: None, machine=MACHINE, home=Path(self.tmp.name),
                   flags={"set": W.parse_sets(["commands.gate=true", "launch.permission_mode=acceptEdits",
                                               f"claude.config_dir={self.acct}"]),
                          "no_verify": True, "no_commit": True})
        # keep the test independent of the developer's own CLAUDE.md
        os.environ["CLAUDE_CONFIG_DIR"] = str(Path(self.tmp.name) / "claude-home")

    def tearDown(self):
        for k in ("AGENTRYKIT_STATE_DIR", "CLAUDE_CONFIG_DIR", "AGENTRYKIT_PROFILE", "AGENTRYKIT_ROLES_DIR"):
            os.environ.pop(k, None)
        self.tmp.cleanup()

    def doctor(self):
        d = D.Doctor(self.root, C.load(self.root))
        d.check_tools = lambda: None      # machine-dependent; covered separately
        rc = d.run()
        return rc, {c.name: c for c in d.checks}, d

    def test_fresh_init_passes(self):
        rc, checks, d = self.doctor()
        self.assertEqual(rc, 0, [(c.name, c.detail) for c in checks.values() if c.status == "fail"])
        self.assertIn(checks["guard"].status, ("warn", "ok"))
        dev = next(r for r in d.budget_rows if r["role"] == "developer")
        self.assertLess(dev["start"], 40000)
        self.assertEqual(dev["mcp"], D.AMBIENT_MCP)         # the account's connectors, on by default

    def test_warns_when_shipped_brief_changed_under_an_override(self):
        from agentrykit import roles as R
        p = R.project_role_path(self.root, "developer")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("# Developer ({{project}})\nmine\n\n<!-- ak:base developer 000000000000 -->\n")
        rc, checks, _ = self.doctor()
        c = checks["role developer upgrade"]
        self.assertEqual(c.status, "warn")
        self.assertIn("shipped developer brief changed since your project override, see ak roles diff developer",
                      c.detail)
        self.assertIn("mine", p.read_text())   # never overwritten

    def test_budget_fails_when_bloated(self):
        (self.root / "CLAUDE.md").write_text("x" * 4 * 20000)       # ~20k tokens of project text
        C.set_key(self.root, "launch.strict_mcp", "false")
        rc, checks, _ = self.doctor()
        self.assertEqual(rc, 1)
        self.assertEqual(checks["budget developer"].status, "fail")
        self.assertIn("strict_mcp", checks["budget developer"].fix)
        self.assertIn("CLAUDE.md", checks["budget developer"].fix)
        self.assertEqual(checks["budget assistant"].status, "warn")  # solo roles warn only

    def test_skills_and_mcp_count(self):
        C.set_key(self.root, "roles.developer.skills", "a")
        C.set_key(self.root, "roles.developer.mcp", "x,y")
        _, _, d = self.doctor()
        dev = next(r for r in d.budget_rows if r["role"] == "developer")
        self.assertEqual((dev["skills"], dev["mcp"]), (D.SKILLS_LIST, 2 * D.PER_MCP_SERVER + D.AMBIENT_MCP))
        C.set_key(self.root, "roles.developer.connectors", "false")   # strict again: only the role's servers
        _, _, d = self.doctor()
        dev = next(r for r in d.budget_rows if r["role"] == "developer")
        self.assertEqual(dev["mcp"], 2 * D.PER_MCP_SERVER)

    def test_role_and_rules_caps(self):
        (self.root / ".agentrykit" / "roles" / "developer.md").write_text("word " * 2000)
        (self.root / ".agentrykit" / "rules.md").write_text("rule " * 2000)
        rc, checks, _ = self.doctor()
        self.assertEqual(rc, 1)
        self.assertEqual(checks["role developer"].status, "fail")
        self.assertEqual(checks["rules.md"].status, "fail")

    def test_guard_required_for_bypass(self):
        from agentrykit import guard as G
        C.set_key(self.root, "launch.permission_mode", "bypass-with-guard")
        self.assertTrue(G.uninstall(self.root))                  # init installed it
        rc, checks, _ = self.doctor()
        self.assertEqual((rc, checks["guard"].status), (1, "fail"))
        C.set_key(self.root, "launch.permission_mode", "acceptEdits")
        rc, checks, _ = self.doctor()
        self.assertEqual(checks["guard"].status, "warn")
        G.install(self.root)
        rc, checks, _ = self.doctor()
        self.assertEqual(checks["guard"].status, "ok")

    def test_watcher_row(self):
        from agentrykit import launch as L
        from agentrykit import watcher as Wt
        with mock.patch.object(L, "has_session", return_value=False):
            _, checks, _ = self.doctor()
        self.assertEqual(checks["watcher"].status, "ok")
        with mock.patch.object(L, "has_session", return_value=True), \
                mock.patch.object(Wt, "running_pid", return_value=None):
            _, checks, _ = self.doctor()
        self.assertEqual(checks["watcher"].status, "fail")
        self.assertIn("ak up", checks["watcher"].fix)
        with mock.patch.object(L, "has_session", return_value=True), \
                mock.patch.object(Wt, "running_pid", return_value=4242):
            _, checks, _ = self.doctor()
        self.assertEqual(checks["watcher"].status, "ok")
        self.assertIn("4242", checks["watcher"].detail)

    def test_shim_on_a_worktree(self):
        """A <state>/bin/ak on a linked worktree fails, and the fix rewrites it from a non-worktree kit."""
        from agentrykit import launch as L
        base = Path(self.tmp.name)
        main_, wt = base / "kit", base / "kit-wt" / "T-1"
        util.run(["git", "init", "-q", "-b", "main", str(main_)], check=True)
        util.run(["git", "-C", str(main_), "-c", "user.email=a@b", "-c", "user.name=a",
                  "commit", "-q", "--allow-empty", "-m", "x"], check=True)
        util.run(["git", "-C", str(main_), "worktree", "add", "-q", "-b", "T-1", str(wt)], check=True)
        with mock.patch.object(D, "_home_dir", return_value=base / "_home"):
            _, checks, _ = self.doctor()
            self.assertNotIn("ak shim", checks)
            ak = Path(os.environ["AGENTRYKIT_STATE_DIR"]) / "bin" / "ak"
            ak.parent.mkdir(parents=True, exist_ok=True)
            ak.write_text(f"#!/bin/sh\nPYTHONPATH={wt}${{PYTHONPATH:+:$PYTHONPATH}} exec py -P -m agentrykit\n")
            rc, checks, d = self.doctor()
            self.assertEqual(checks["ak shim"].status, "fail")
            self.assertIn(str(wt), checks["ak shim"].detail)
            self.assertEqual(rc, 1)
            d.fixers[next(i for i, c in enumerate(d.checks) if c.name == "ak shim")]()
            self.assertIsNone(L.worktree_main(L.shim_pythonpath(ak)))   # this suite may itself run in a worktree
            _, checks, _ = self.doctor()
            self.assertNotIn("ak shim", checks)

    def test_home_rows(self):
        """ticker/web while Home is open, stale allot.json, web token mode."""
        import datetime as dt
        home = Path(self.tmp.name) / "_home"
        with mock.patch.object(D, "_home_dir", return_value=home):
            _, checks, _ = self.doctor()
            self.assertNotIn("home ticker", checks)          # no Home yet: no rows
            home.mkdir()
            with mock.patch.object(D, "_home_session_up", return_value=True):
                _, checks, _ = self.doctor()
            self.assertEqual(checks["home ticker"].status, "warn")
            self.assertEqual(checks["home web"].status, "warn")
            (home / "pid").write_text(str(os.getpid()))
            web = home / "web.json"
            # web.json's pid must be the page itself, not any live process
            page = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)",
                                     "agentrykit", "home", "web", "--serve"])
            self.addCleanup(lambda: (page.kill(), page.wait()))
            web.write_text(json.dumps({"pid": page.pid, "port": 1, "token": "t"}))
            os.chmod(web, 0o644)
            old = (dt.datetime.now().astimezone() - dt.timedelta(minutes=12)).isoformat(timespec="seconds")
            (home / "allot.json").write_text(json.dumps({"at": old, "slots": {}}))
            with mock.patch.object(D, "_home_session_up", return_value=True):
                rc, checks, _ = self.doctor()
            self.assertEqual(checks["home ticker"].status, "ok")
            self.assertIn(str(page.pid), checks["home web"].detail)
            self.assertEqual(checks["allot.json"].status, "warn")
            self.assertEqual(checks["web token"].status, "fail")
            self.assertEqual(rc, 1)
            os.chmod(web, 0o600)
            (home / "allot.json").write_text(json.dumps({"at": dt.datetime.now().astimezone().isoformat(), "slots": {}}))
            with mock.patch.object(D, "_home_session_up", return_value=False):
                _, checks, _ = self.doctor()
            self.assertEqual(checks["web token"].status, "ok")
            self.assertEqual(checks["allot.json"].status, "ok")
            (home / "pid").write_text("999999999")             # dead pid, Home closed: no nag
            (home / "allot.json").write_text(json.dumps({"at": old, "slots": {}}))
            with mock.patch.object(D, "_home_session_up", return_value=False):
                _, checks, _ = self.doctor()
            self.assertNotIn("home ticker", checks)
            self.assertEqual(checks["allot.json"].status, "ok")

    def test_floor_default_is_the_measured_one(self):
        self.assertEqual(C.SCHEMA["budget.claude_floor_tokens"].default, 15000)

    def test_guard_fallback_without_module(self):
        from agentrykit import guard as G
        s = G.local_settings_path(self.root)      # where init puts the hook now
        s.write_text(json.dumps({"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
            {"type": "command", "command": "python3 -m agentrykit.guard hook"}]}]}}))
        self.assertTrue(D._guard_in_settings(self.root))
        s.write_text("{}")
        self.assertFalse(D._guard_in_settings(self.root))

    def test_guard_installed_by_init_and_self_tested(self):
        rc, checks, _ = self.doctor()
        self.assertEqual(checks["guard"].status, "ok", checks["guard"].detail)
        from agentrykit import guard as G
        with mock.patch.object(G, "decide", return_value=None):
            C.set_key(self.root, "launch.permission_mode", "bypass-with-guard")
            rc, checks, _ = self.doctor()
        self.assertEqual((rc, checks["guard"].status), (1, "fail"))
        self.assertIn("push", checks["guard"].detail)

    def test_login_main_branch_and_commands(self):
        C.set_key(self.root, "claude.config_dir", str(Path(self.tmp.name) / "nope"))
        C.set_key(self.root, "project.main_branch", "trunk")
        C.set_key(self.root, "commands.lint", "no-such-linter-xyz .")
        rc, checks, _ = self.doctor()
        self.assertEqual(rc, 1)
        self.assertEqual([c.status for c in checks.values() if "nope does not exist" in c.detail], ["fail"])
        self.assertEqual(checks["main branch"].status, "fail")
        self.assertEqual(checks["commands.lint"].status, "warn")

    def test_versions_and_exe_parsing(self):
        self.assertEqual(D._ver("tmux 3.4"), (3, 4))
        self.assertEqual(D._ver("git version 2.43.0"), (2, 43, 0))
        self.assertGreaterEqual(D._ver("tmux next-3.5a"), (3, 5))
        self.assertEqual(D._first_exe("FOO=1 npm test"), "npm")
        self.assertTrue(D._exe_found("true", self.root))

    def test_cli_json_and_missing_config(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = main(["doctor", "--json", "--dir", str(self.root)])
        data = json.loads(out.getvalue())
        self.assertIn("budget", data)
        self.assertEqual(rc, 0 if data["ok"] else 1)
        bare = Path(self.tmp.name) / "bare"
        util.run(["git", "init", "-q", str(bare)], check=True)
        with contextlib.redirect_stdout(io.StringIO()) as o:
            self.assertEqual(main(["doctor", "--dir", str(bare)]), 1)
        self.assertIn("ak init", o.getvalue())

    def test_probe_parses_usage(self):
        d = D.Doctor(self.root, C.load(self.root))
        fake = util.subprocess.CompletedProcess([], 0, json.dumps(
            {"usage": {"input_tokens": 5, "cache_creation_input_tokens": 20000, "cache_read_input_tokens": 1000}}), "")
        with mock.patch.object(D.util, "which", return_value="/x/claude"), \
                mock.patch.object(D.util, "run", return_value=fake):
            d.probe()
        c = d.checks[-1]
        self.assertEqual(c.status, "ok")
        self.assertIn("21.0k", c.detail)


    def rows(self, **kw):
        d = D.Doctor(self.root, C.load(self.root), **kw)
        d.check_tools = lambda: None
        rc = d.run()
        return rc, d.checks

    def test_gate_verified_row(self):
        C.set_key(self.root, "commands.gate_verified", "fail (log /tmp/x.log)")
        _, checks = self.rows()
        gate = next(c for c in checks if c.name == "gate")
        self.assertEqual(gate.status, "warn")
        self.assertIn("fail", gate.detail)
        C.set_key(self.root, "commands.gate_verified", "pass 12s")
        _, checks = self.rows()
        self.assertEqual(next(c for c in checks if c.name == "gate").status, "ok")

    def test_slim_gate_without_main_check_warns(self):
        """With gate_slim, nothing on the merge path runs the full suite: main_check must."""
        C.set_key(self.root, "commands.gate_slim", "true")
        _, checks = self.rows()
        row = next(c for c in checks if c.name == "main check")
        self.assertEqual(row.status, "warn")
        self.assertIn("nothing runs the full suite", row.detail)
        C.set_key(self.root, "commands.main_check", "true")
        _, checks = self.rows()
        self.assertNotIn("nothing runs", next(c for c in checks if c.name == "main check").detail)

    def test_main_unchecked_warns(self):
        """Main left unchecked (deferred, could not start, timed out) is a warning with its reason."""
        from agentrykit import maincheck
        C.set_key(self.root, "commands.main_check", "true")
        maincheck._save(self.root, {"unchecked": {"sha": "a" * 40, "at": "2026-12-11 11:50", "merges": 7,
                                                  "kind": "deferred", "reason": "GitLab API out of reach (VPN?)"}})
        _, checks = self.rows()
        row = next(c for c in checks if c.name == "main check")
        self.assertEqual(row.status, "warn")
        self.assertIn("main unchecked since 2026-12-11 11:50 (7 merges): GitLab API out of reach (VPN?)", row.detail)

    def test_caps_rows(self):
        C.set_key(self.root, "limits.max_chats", "16")     # a ceiling, no warning on a small machine
        C.set_key(self.root, "roles.developer.cap", "3")
        C.set_key(self.root, "commands.gate_verified", "pass 900s")
        rc, checks = self.rows(machine=(2, 4.0))
        caps = [c for c in checks if c.name == "caps"]
        self.assertEqual([c.status for c in caps], ["ok", "warn"])
        self.assertIn("a ceiling", caps[0].detail)
        self.assertIn("roles.developer.cap 2", caps[1].fix)
        self.assertEqual(rc, 0)
        C.set_key(self.root, "limits.max_chats", "4")
        C.set_key(self.root, "roles.developer.cap", "1")
        _, checks = self.rows(machine=(8, 16.0))
        self.assertEqual([c.status for c in checks if c.name == "caps"], ["ok"])

    def test_secrets_row(self):
        kit = util.kit_dir(self.root)
        (kit / "notes.md").write_text("ask owner@example.com or sam@example.invalid\n")
        _, checks = self.rows()
        self.assertEqual(next(c for c in checks if c.name == "secrets").status, "ok")
        (kit / "notes.md").write_text("mail sam.lee@acme.local\nkey: sk-ant-" + "a1" * 20 + "\n")
        rc, checks = self.rows()
        sec = next(c for c in checks if c.name == "secrets")
        self.assertEqual((rc, sec.status), (1, "fail"))
        self.assertIn("notes.md:1 (email address)", sec.detail)
        self.assertIn("notes.md:2 (key-like string)", sec.detail)
        self.assertNotIn("sk-ant", sec.detail)

    def test_size_rows_learned_claude_md_and_near(self):
        cfg = C.load(self.root)
        bmax, rmax = cfg.get("budget.brief_tokens_max"), cfg.get("budget.rules_tokens_max")
        learned = util.kit_dir(self.root) / "learned"
        learned.mkdir()
        (learned / "developer.md").write_text("x" * 4 * (bmax + 10))
        (util.kit_dir(self.root) / "rules.md").write_text("x" * 4 * int(rmax * 0.95))
        (self.root / "CLAUDE.md").write_text("x" * 4 * (D.CLAUDE_MD_MAX + 10))
        rc, checks = self.rows()
        by = {c.name: c for c in checks}
        self.assertEqual(rc, 1)
        self.assertEqual(by["learned developer"].status, "fail")
        self.assertEqual(by["CLAUDE.md"].status, "fail")
        self.assertEqual(by["rules.md"].status, "warn")

    def test_a_brief_near_the_cap_warns_only_its_editor(self):
        """A fresh install must not open with a warning about a brief the kit ships."""
        from agentrykit import roles as R
        with mock.patch.object(D, "NEAR", 0.0):     # every brief counts as near
            by = {c.name: c for c in self.rows()[1]}
            self.assertEqual(by["role developer"].status, "ok")
            p = R.project_role_path(self.root, "developer")
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("Short developer brief.\n")
            by = {c.name: c for c in self.rows()[1]}
        self.assertEqual(by["role developer"].status, "warn")

    def test_board_unreadable(self):
        board = C.load(self.root).state_dir / "board"
        board.mkdir(parents=True, exist_ok=True)
        (board / "T-1.json").write_text("{")
        rc, checks = self.rows()
        self.assertEqual((rc, next(c for c in checks if c.name == "board").status), (1, "fail"))

    def test_estimate_sums_and_uses_probe_floor(self):
        cfg = C.load(self.root)
        e = D.estimate_start_tokens(self.root, cfg, "developer")
        self.assertEqual(e["start"], sum(e[k] for k in ("floor", "project_text", "role_def", "mcp", "skills",
                                                         "git_status")))
        self.assertEqual(e["after_brief"] - e["start"], D.TICKET_PACKET + D.RULE_BY_NUMBER)
        self.assertEqual((e["floor"], e["floor_from"]), (cfg.get("budget.claude_floor_tokens"), "config"))
        util.atomic_write(cfg.state_dir / D.PROBE_FILE, json.dumps({"floor": 18000, "tokens": 20000}))
        e2 = D.estimate_start_tokens(self.root, cfg, "developer")
        self.assertEqual((e2["floor"], e2["floor_from"]), (18000, "probe"))
        self.assertEqual(e2["start"] - e["start"], 18000 - e["floor"])

    def test_probe_with_injected_runner(self):
        cfg = C.load(self.root)
        calls = []

        def runner(argv, **kw):
            calls.append((argv, kw))
            out = "claude 9.9.9" if argv[1:] == ["--version"] else json.dumps(
                {"usage": {"input_tokens": 3, "cache_creation_input_tokens": 19000, "cache_read_input_tokens": 997}})
            return util.subprocess.CompletedProcess(argv, 0, out, "")
        n = D.probe_start_tokens(self.root, cfg, "developer", runner=runner)
        self.assertEqual(n, 20000)
        argv, kw = calls[0]
        self.assertEqual(argv[argv.index("--model") + 1], "haiku")
        self.assertEqual(argv[-6:], ["-p", "ok", "--output-format", "json", "--max-turns", "1"])
        self.assertNotIn("--strict-mcp-config", argv)      # connectors on by default
        self.assertNotIn("Follow your role", " ".join(argv))
        self.assertEqual(kw["env"]["AGENTRYKIT_ROLE"], "developer")
        saved = json.loads((cfg.state_dir / D.PROBE_FILE).read_text())
        self.assertEqual((saved["role"], saved["tokens"], saved["claude_version"]), ("developer", 20000, "claude 9.9.9"))
        self.assertTrue(0 < saved["floor"] <= 20000)
        self.assertIn("at", saved)
        bad = lambda argv, **kw: util.subprocess.CompletedProcess(argv, 1, "", "not signed in")
        with self.assertRaises(D.ProbeError):
            D.probe_start_tokens(self.root, cfg, "developer", runner=bad)
        checks = D.run_checks(self.root, cfg, probe=True, runner=runner, machine=(8, 32.0))
        self.assertEqual(next(c for c in checks if c.name == "probe").status, "ok")

if __name__ == "__main__":
    unittest.main()
