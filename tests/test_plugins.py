"""Plugins A1: manifest, registry + content hash, install/enable/disable/remove, plugin config, invariance."""
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import dispatch as D
from agentrykit import guard, logins
from agentrykit import plugins as P
from agentrykit import util
from agentrykit.cli import main

FIX = Path(__file__).resolve().parent / "fixtures" / "plugins"
HELP_BASE = Path(__file__).resolve().parent / "fixtures" / "help-base.txt"


def git(*args, cwd=None):
    return util.run(["git", "-c", "user.email=a@example.invalid", "-c", "user.name=a", *args], cwd=cwd, check=True)


class PluginTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.env = {"XDG_CONFIG_HOME": str(self.d / "cfg"), "XDG_DATA_HOME": str(self.d / "data"),
                    "XDG_STATE_HOME": str(self.d / "state"), "AGENTRYKIT_PROFILE": str(self.d / "profile.toml"),
                    "COLUMNS": "100"}
        self._env = mock.patch.dict(os.environ, self.env)
        self._env.start()
        for k in ("AGENTRYKIT_NO_PLUGINS", "AGENTRYKIT_STATE_DIR"):
            os.environ.pop(k, None)
        self.root = self.d / "proj"
        git("init", "-q", "-b", "main", str(self.root))
        git("commit", "-q", "--allow-empty", "-m", "x", cwd=self.root)
        (self.root / ".agentrykit").mkdir()
        (self.root / ".agentrykit" / "config.toml").write_text('[project]\nname = "proj"\n')
        self.pid = util.project_id(self.root)
        P.reset_cache()
        self.tty = mock.patch.object(P, "_is_tty", return_value=True)
        self.tty.start()

    def tearDown(self):
        self.tty.stop()
        self._env.stop()
        P.reset_cache()
        for m in [m for m in sys.modules if m.split(".")[0] in ("echo_plugin", "crashy_plugin", "greedy_plugin")]:
            del sys.modules[m]
        sys.path[:] = [p for p in sys.path if not p.startswith(str(self.d))]
        self.tmp.cleanup()

    def plugin_copy(self, name: str) -> Path:
        dst = self.d / "src" / name
        shutil.copytree(FIX / name, dst, ignore=shutil.ignore_patterns("__pycache__"))
        return dst

    def install(self, src, answer=None, **kw):
        out = []
        name = answer if answer is not None else P.parse_manifest(src).name
        with mock.patch.object(P, "_ask", return_value=name):
            res = P.install(str(src), out=out.append, **kw)
        return res, "\n".join(out)

    def ak(self, *argv):
        o, e = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(o), contextlib.redirect_stderr(e):
            try:
                code = main(list(argv))
            except SystemExit as x:          # --help
                code = x.code or 0
        return code, o.getvalue(), e.getvalue()


class ManifestTest(PluginTestBase):
    def raw(self, **over):
        r = {"plugin": {"name": "demo", "version": "0.1.0", "api": 1, "module": "demo"}}
        for k, v in over.items():
            r[k] = v
        return r

    def test_echo_parses_with_defaults_filled(self):
        m = P.parse_manifest(FIX / "echo")
        self.assertEqual((m.name, m.api, m.module), ("echo", 1, "echo_plugin"))
        self.assertEqual(m.hooks["duties"], ["tick"])
        self.assertFalse(m.runs["network"])
        self.assertEqual(len(m.guard_deny), 1)
        m2 = P.manifest_from_dict(self.raw())
        self.assertEqual(m2.hooks["duties"], [])
        self.assertFalse(m2.hooks["cap_bonus"])

    def test_required_keys(self):
        for k in ("name", "version", "api", "module"):
            raw = self.raw()
            del raw["plugin"][k]
            with self.subTest(k=k), self.assertRaisesRegex(P.PluginError, f"missing plugin.{k}"):
                P.manifest_from_dict(raw)

    def test_unknown_keys_and_sections_are_errors(self):
        for raw, msg in ((self.raw(hooks={"acount_picker": True}), "unknown key hooks.acount_picker"),
                         (self.raw(extra={"x": 1}), r"unknown section \[extra\]"),
                         (self.raw(guard={"deny": [{"pattern": "x", "why": "y", "wy": "z"}]}), "unknown key guard.deny"),
                         (self.raw(guard={"permit": []}), "unknown key guard.permit")):
            with self.subTest(msg=msg), self.assertRaisesRegex(P.PluginError, msg):
                P.manifest_from_dict(raw)

    def test_types_checked(self):
        raw = self.raw()
        raw["plugin"]["api"] = True
        with self.assertRaisesRegex(P.PluginError, "plugin.api: expected int"):
            P.manifest_from_dict(raw)
        with self.assertRaisesRegex(P.PluginError, "hooks.command: expected bool"):
            P.manifest_from_dict(self.raw(hooks={"command": "yes"}))

    def test_name_rules(self):
        for bad in ("Demo", "1demo", "d", "demo_x", "a" * 40):
            raw = self.raw()
            raw["plugin"]["name"] = bad
            with self.subTest(bad=bad), self.assertRaisesRegex(P.PluginError, "plugin.name"):
                P.manifest_from_dict(raw)

    def test_api_and_kit_version_gates(self):
        raw = self.raw()
        raw["plugin"]["api"] = P.PLUGIN_API + 1
        with self.assertRaisesRegex(P.PluginError, "needs a newer AgentryKit"):
            P.manifest_from_dict(raw)
        raw = self.raw()
        raw["plugin"]["requires_kit"] = ">=9.0.0"
        with self.assertRaisesRegex(P.PluginError, "needs AgentryKit >=9.0.0"):
            P.manifest_from_dict(raw)
        raw["plugin"]["requires_kit"] = ">=0.1"
        P.manifest_from_dict(raw)
        self.assertTrue(P.kit_satisfies(">=0.2.0", "0.2.0"))
        self.assertFalse(P.kit_satisfies(">=0.2.0", "0.1.9"))
        with self.assertRaisesRegex(P.PluginError, "requires_kit"):
            P.kit_satisfies("~0.2", "0.2.0")

    def test_guard_rules_refused_at_parse(self):
        with self.assertRaises(P.PluginError) as cm:
            P.parse_manifest(FIX / "greedy")
        msg = str(cm.exception)
        self.assertIn("'push' can never be relaxed", msg)
        self.assertIn("too broad", msg)

    def test_guard_rule_checks(self):
        def allow(relaxes, pattern, name="demo"):
            return P.manifest_from_dict({"plugin": {"name": name, "version": "1", "api": 1, "module": "m"},
                                         "guard": {"allow": [{"relaxes": relaxes, "pattern": pattern, "why": "w"}]}})
        ok = allow("messages", r"^gh issue comment \d+ --body-file \S+$")
        self.assertEqual(ok.guard_allow[0]["relaxes"], "messages")
        for key in ("push", "tag", "deploy", "release", "money", "delete_data", "secrets", "extra_deny", "nope"):
            with self.subTest(key=key), self.assertRaises(P.PluginError):
                allow(key, r"^something exact$")
        for pat in (".*", "(", "x?", r"git push.*", r"cat .*", r"gh issue comment 1 --body x && git push"):
            with self.subTest(pat=pat), self.assertRaises(P.PluginError):
                allow("messages", pat)
        with self.assertRaisesRegex(P.PluginError, "own config file"):
            allow("settings", r"^sed -i s/a/b/ \.claude/settings\.json$")
        allow("settings", r"^ak plugin config demo set \S+ \S+$".replace("ak plugin config demo",
                                                                          r"cp x ~/\.config/agentrykit/plugins/demo\.toml #"))
        with self.assertRaisesRegex(P.PluginError, "matches every command"):
            P.manifest_from_dict({"plugin": {"name": "demo", "version": "1", "api": 1, "module": "m"},
                                  "guard": {"deny": [{"pattern": "", "why": "w"}]}})


class HashTest(PluginTestBase):
    def test_hash_ignores_vcs_and_bytecode_and_sees_edits(self):
        src = self.plugin_copy("echo")
        h = P.content_hash(src)
        (src / ".git").mkdir()
        (src / ".git" / "HEAD").write_text("x")
        (src / "echo_plugin" / "__pycache__").mkdir()
        (src / "echo_plugin" / "__pycache__" / "x.cpython-311.pyc").write_bytes(b"\0")
        self.assertEqual(P.content_hash(src), h)
        (src / "echo_plugin" / "__init__.py").write_text("# changed\n")
        self.assertNotEqual(P.content_hash(src), h)
        (src / "echo_plugin" / "__init__.py").write_text((FIX / "echo" / "echo_plugin" / "__init__.py").read_text())
        self.assertEqual(P.content_hash(src), h)
        (src / "new.txt").write_text("")
        self.assertNotEqual(P.content_hash(src), h)


class InstallTest(PluginTestBase):
    def test_path_copy_records_entry_and_enables_here(self):
        src = self.plugin_copy("echo")
        res, text = self.install(src, projects=[self.pid])
        self.assertIn('Plugin "echo" 0.1.0', text)
        self.assertIn("runs as you", text)
        self.assertIn("(cap_bonus)", text)
        self.assertIn("It ADDS guard blocks", text)
        dest = util.plugins_dir() / "echo"
        self.assertTrue(dest.is_dir() and not dest.is_symlink())
        e = P.read_registry()["plugins"]["echo"]
        self.assertEqual(e["sha256"], P.content_hash(dest))
        self.assertEqual(e["projects"], [self.pid])
        self.assertFalse(e["linked"])
        for k in ("name", "version", "source", "ref", "sha256", "installed_at", "linked", "hooks", "runs",
                  "guard_allow", "guard_deny", "projects", "commit"):
            self.assertIn(k, e)
        self.assertEqual(e["guard_deny"][0]["why"], "echo's switch is for the human")
        # a snapshot: editing the source changes nothing installed
        (src / "echo_plugin" / "__init__.py").write_text("raise SystemExit\n")
        self.assertEqual(P.content_hash(dest), e["sha256"])
        self.assertEqual([x["name"] for x in P.enabled_entries(self.root)], ["echo"])

    def test_link_symlinks_and_marks_entry(self):
        src = self.plugin_copy("echo")
        res, _ = self.install(src, link=True, projects=[self.pid])
        dest = util.plugins_dir() / "echo"
        self.assertTrue(dest.is_symlink())
        self.assertTrue(res.entry["linked"])
        P.remove("echo")
        self.assertFalse(dest.exists() or dest.is_symlink())
        self.assertTrue((src / "ak-plugin.toml").exists(), "remove of a linked plugin must not touch its source")

    def test_git_url_with_ref_records_commit(self):
        work = self.plugin_copy("echo")
        git("init", "-q", "-b", "main", cwd=work)
        git("add", "-A", cwd=work)
        git("commit", "-q", "-m", "v1", cwd=work)
        git("tag", "v0.1.0", cwd=work)
        v1 = git("rev-parse", "HEAD", cwd=work).stdout.strip()
        (work / "NOTES.md").write_text("later\n")
        git("add", "-A", cwd=work)
        git("commit", "-q", "-m", "v2", cwd=work)
        bare = self.d / "echo.git"
        git("clone", "-q", "--bare", str(work), str(bare))
        res, text = self.install(f"file://{bare}", answer="echo", ref="v0.1.0", projects=[self.pid])
        self.assertEqual(res.entry["commit"], v1)
        self.assertEqual(res.entry["ref"], "v0.1.0")
        self.assertIn(f"commit {v1[:7]}", text)
        dest = util.plugins_dir() / "echo"
        self.assertFalse((dest / ".git").exists())
        self.assertFalse((dest / "NOTES.md").exists())
        res2, _ = self.install(f"file://{bare}", answer="echo")      # default: remote HEAD = an upgrade
        self.assertTrue(res2.upgraded)
        self.assertTrue((dest / "NOTES.md").exists())
        self.assertEqual(res2.entry["projects"], [self.pid], "upgrade keeps the enabled projects")
        with self.assertRaisesRegex(P.PluginError, "no ref"):
            self.install(f"file://{bare}", answer="echo", ref="nope")

    def test_refused_consent_leaves_nothing(self):
        src = self.plugin_copy("echo")
        with self.assertRaisesRegex(P.PluginError, "cancelled"):
            self.install(src, answer="yes", projects=[self.pid])
        self.assertFalse(util.plugins_registry_path().exists())
        self.assertEqual(list(util.plugins_dir().glob("*")) if util.plugins_dir().exists() else [], [])

    def test_no_tty_rules(self):
        self.tty.stop()
        with mock.patch.object(P, "_is_tty", return_value=False):
            src = self.plugin_copy("echo")
            with self.assertRaisesRegex(P.PluginError, "--yes-i-read-it"):
                P.install(str(src), out=lambda s: None)
            with mock.patch.object(P, "_ask", side_effect=AssertionError("must not prompt")):
                res = P.install(str(src), yes_i_read_it=True, out=lambda s: None)
            self.assertEqual(res.name, "echo")
            runner = self.d / "src" / "runner"
            shutil.copytree(FIX / "crashy", runner)
            t = (runner / "ak-plugin.toml").read_text().replace('name = "crashy"', 'name = "runner"')
            (runner / "ak-plugin.toml").write_text(t + "\n[runs]\nexternal_commands = true\n")
            with self.assertRaisesRegex(P.PluginError, "never installed unattended"):
                P.install(str(runner), yes_i_read_it=True, out=lambda s: None)
            self.assertNotIn("runner", P.read_registry()["plugins"])
        self.tty.start()

    def test_builtin_and_reserved_names_refused(self):
        for name in ("board", "merge", "plugin", "guard"):
            src = self.d / "src" / name
            shutil.copytree(FIX / "crashy", src)
            t = (src / "ak-plugin.toml").read_text().replace('name = "crashy"', f'name = "{name}"')
            (src / "ak-plugin.toml").write_text(t)
            with self.subTest(name=name), self.assertRaisesRegex(P.PluginError, "built-in"):
                self.install(src)

    def test_greedy_refused_before_any_prompt(self):
        with mock.patch.object(P, "_ask", side_effect=AssertionError("must not prompt")):
            with self.assertRaisesRegex(P.PluginError, "guard rules refused"):
                P.install(str(FIX / "greedy"), out=lambda s: None)
        self.assertFalse(util.plugins_registry_path().exists())

    def test_upgrade_asks_again_only_for_new_grants(self):
        src = self.plugin_copy("echo")
        self.install(src, projects=[self.pid])
        man = src / "ak-plugin.toml"
        man.write_text(man.read_text().replace('version = "0.1.0"', 'version = "0.1.1"'))
        with mock.patch.object(P, "_ask", side_effect=AssertionError("same grants: no prompt")):
            out = []
            res = P.install(str(src), out=out.append)
        self.assertTrue(res.upgraded)
        self.assertIn("no change in hooks, runs or guard rules", "\n".join(out))
        self.assertEqual(P.read_registry()["plugins"]["echo"]["version"], "0.1.1")
        man.write_text(man.read_text() + '\n[[guard.allow]]\nrelaxes = "messages"\n'
                       "pattern = '^gh issue comment \\d+ --body-file \\S+$'\nwhy = \"summary\"\n")
        with mock.patch.object(P, "_ask", return_value="no"):
            with self.assertRaisesRegex(P.PluginError, "cancelled"):
                P.install(str(src), out=out.append)
        self.assertIn("+ guard_allow: ^gh issue comment", "\n".join(out))
        self.assertEqual(P.read_registry()["plugins"]["echo"]["guard_allow"], [], "refused upgrade keeps the old grant")
        res, _ = self.install(src)
        self.assertEqual(len(res.entry["guard_allow"]), 1)
        # an upgrade that only narrows (drops a hook) needs no typed name
        man.write_text(man.read_text().replace("doctor = true", "doctor = false"))
        with mock.patch.object(P, "_ask", side_effect=AssertionError("narrowing: no prompt")):
            P.install(str(src), out=lambda s: None)


class EnableRemoveTest(PluginTestBase):
    def test_enable_disable_per_project_and_all(self):
        src = self.plugin_copy("echo")
        self.install(src)
        self.assertEqual(P.enabled_entries(self.root), [])
        P.set_enabled("echo", True, self.pid)
        self.assertEqual(len(P.enabled_entries(self.root)), 1)
        P.set_enabled("echo", False, self.pid)
        self.assertEqual(P.enabled_entries(self.root), [])
        P.set_enabled("echo", True, P.ALL_PROJECTS)
        self.assertEqual(P.read_registry()["plugins"]["echo"]["projects"], ["*"])
        self.assertEqual(len(P.enabled_entries(self.root)), 1)
        with self.assertRaisesRegex(P.PluginError, "all projects"):
            P.set_enabled("echo", False, self.pid)
        P.set_enabled("echo", False, P.ALL_PROJECTS)
        self.assertEqual(P.enabled_entries(self.root), [])
        with self.assertRaisesRegex(P.PluginError, "no plugin named"):
            P.set_enabled("nope", True, self.pid)

    def test_remove_deletes_code_entry_config_and_lists_state(self):
        src = self.plugin_copy("echo")
        self.install(src, projects=[self.pid])
        P.write_plugin_config("echo", {"a": 1})
        sd = util.plugin_state_dir(self.root, "echo")
        (sd / "log").write_text("x")
        left = P.remove("echo")
        self.assertNotIn("echo", P.read_registry()["plugins"])
        self.assertFalse((util.plugins_dir() / "echo").exists())
        self.assertFalse(util.plugin_config_path("echo").exists())
        self.assertEqual(left, [str(sd)])
        self.install(src, projects=[self.pid])
        P.write_plugin_config("echo", {"a": 1})
        left = P.remove("echo", keep_config=True)
        self.assertTrue(util.plugin_config_path("echo").exists())
        self.assertIn(str(util.plugin_config_path("echo")), left)

    def test_forget_project_keeps_code_and_config(self):
        src = self.plugin_copy("echo")
        self.install(src, projects=[self.pid, "other-1234"])
        P.write_plugin_config("echo", {"a": 1})
        self.assertEqual(P.forget_project(self.pid), ["echo"])
        e = P.read_registry()["plugins"]["echo"]
        self.assertEqual(e["projects"], ["other-1234"])
        self.assertTrue((util.plugins_dir() / "echo").is_dir())
        self.assertTrue(util.plugin_config_path("echo").exists())

    def test_uninstall_purge_drops_project(self):
        from agentrykit import uninstall as U
        src = self.plugin_copy("echo")
        self.install(src, projects=[self.pid])
        os.environ["AGENTRYKIT_STATE_DIR"] = str(self.d / "kitstate")
        out = []
        U.run_uninstall(self.root, purge=True, yes=True, out=out.append, stop_procs=False)
        self.assertEqual(P.read_registry()["plugins"]["echo"]["projects"], [])
        self.assertTrue((util.plugins_dir() / "echo").is_dir())
        self.assertTrue(any("dropped this project from plugin(s): echo" in x for x in out), out)


class ConfigTest(PluginTestBase):
    def test_paths_live_in_user_dirs_never_the_project(self):
        self.assertEqual(util.plugin_config_path("echo"), self.d / "cfg" / "agentrykit" / "plugins" / "echo.toml")
        self.assertEqual(util.plugins_registry_path(), self.d / "cfg" / "agentrykit" / "plugins.json")
        self.assertEqual(util.plugins_dir(), self.d / "data" / "agentrykit" / "plugins")
        self.assertTrue(str(util.plugin_state_dir(self.root, "echo", create=False)).endswith("/plugins/echo"))
        self.assertNotIn(str(self.root), str(util.plugin_config_path("echo")))

    def test_set_get_show_and_0600(self):
        src = self.plugin_copy("echo")
        self.install(src, projects=[self.pid])
        code, out, err = self.ak("plugin", "config", "echo", "set", "night.start", '"00:00"')
        self.assertEqual(code, 0, err)
        self.ak("plugin", "config", "echo", "set", "limits.max", "3")
        self.ak("plugin", "config", "echo", "set", "name", "plain words")
        p = util.plugin_config_path("echo")
        self.assertEqual(p.stat().st_mode & 0o777, 0o600)
        self.assertEqual(P.read_plugin_config("echo"),
                         {"night": {"start": "00:00"}, "limits": {"max": 3}, "name": "plain words"})
        self.assertEqual(self.ak("plugin", "config", "echo", "get", "limits.max")[1].strip(), "3")
        self.assertEqual(self.ak("plugin", "config", "echo", "get", "night.start")[1].strip(), "00:00")
        self.assertEqual(self.ak("plugin", "config", "echo", "get", "nope")[0], 1)
        self.assertEqual(self.ak("plugin", "config", "echo", "path")[1].strip(), str(p))
        self.assertIn("[night]", self.ak("plugin", "config", "echo", "show")[1])
        # the project's committed config is untouched
        self.assertEqual((self.root / ".agentrykit" / "config.toml").read_text(), '[project]\nname = "proj"\n')

    def test_array_of_tables_roundtrip(self):
        tree = {"allow": [{"id": "a", "kind": "x"}, {"id": "b", "kind": "y"}], "commands": {"held": "cmd {from}"}}
        P.write_plugin_config("echo", tree)
        self.assertEqual(P.read_plugin_config("echo"), tree)

    def test_validate_warns_on_readable_file_and_uses_plugin_validator(self):
        src = self.plugin_copy("echo")
        self.install(src, projects=[self.pid])
        P.write_plugin_config("echo", {"a": 1})
        os.chmod(util.plugin_config_path("echo"), 0o644)
        _, w = P.validate_plugin_config("echo", {"a": 1})
        self.assertTrue(any("chmod 600" in x for x in w))
        api = P.Api(P.parse_manifest(FIX / "echo"))
        api.config_schema({}, lambda t: (["bad a"] if t.get("a") != 2 else [], []))
        e, _ = P.validate_plugin_config("echo", {"a": 1}, api)
        self.assertEqual(e, ["bad a"])

    def test_config_of_unknown_plugin(self):
        self.assertEqual(self.ak("plugin", "config", "nope", "show")[0], 1)


class LoaderTest(PluginTestBase):
    def test_no_registry_imports_nothing(self):
        self.assertFalse(P.load_plugins(self.root))
        self.assertNotIn("echo_plugin", sys.modules)

    def test_loads_enabled_and_records_registrations(self):
        self.install(self.plugin_copy("echo"), projects=[self.pid])
        L = P.load_plugins(self.root)
        api = L.plugins["echo"].api
        self.assertTrue(callable(api.cap_bonus_fn) and callable(api.doctor_fn))
        self.assertEqual(list(api.duties), ["tick"])
        self.assertIs(P.load_plugins(self.root), L, "cached per process")

    def test_env_escape_hatch(self):
        self.install(self.plugin_copy("echo"), projects=[self.pid])
        with mock.patch.dict(os.environ, {"AGENTRYKIT_NO_PLUGINS": "1"}):
            self.assertFalse(P.load_plugins(self.root))
        self.assertNotIn("echo_plugin", sys.modules)

    def test_hash_drift_disables_with_one_stderr_line(self):
        self.install(self.plugin_copy("echo"), projects=[self.pid])
        f = util.plugins_dir() / "echo" / "echo_plugin" / "__init__.py"
        f.write_text(f.read_text() + "\n# edited\n")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            L = P.load_plugins(self.root)
            P._CACHE.clear()
            P.load_plugins(self.root)
        self.assertNotIn("echo", L.plugins)
        self.assertIn("changed since you installed it", L.off["echo"])
        self.assertEqual(err.getvalue().count("ak: plugin echo is off"), 1)

    def test_import_does_not_drift_the_hash(self):
        self.install(self.plugin_copy("echo"), projects=[self.pid])
        self.assertIn("echo", P.load_plugins(self.root).plugins)
        P.reset_cache()
        sys.modules.pop("echo_plugin", None)
        self.assertIn("echo", P.load_plugins(self.root, quiet=True).plugins)

    def test_crashy_and_undeclared_hooks_leave_kit_working(self):
        self.install(self.plugin_copy("crashy"), projects=[self.pid])
        undeclared = self.plugin_copy("echo")
        (undeclared / "ak-plugin.toml").write_text(
            (undeclared / "ak-plugin.toml").read_text().replace("doctor = true", "doctor = false"))
        self.install(undeclared, projects=[self.pid])
        with contextlib.redirect_stderr(io.StringIO()):
            L = P.load_plugins(self.root)
        self.assertEqual(L.plugins, {})
        self.assertIn("boom in register", L.off["crashy"])
        self.assertIn("does not declare it", L.off["echo"])
        self.assertEqual(self.ak("plugin", "list")[0], 0)

    def test_hooks_come_from_the_grant_not_the_manifest_on_disk(self):
        self.install(self.plugin_copy("echo"), projects=[self.pid])
        reg = P.read_registry()
        reg["plugins"]["echo"]["hooks"]["doctor"] = False
        P.write_registry(reg)
        with contextlib.redirect_stderr(io.StringIO()):
            L = P.load_plugins(self.root)
        self.assertIn("does not declare it", L.off["echo"])

    def test_duty_interval_floor(self):
        api = P.Api(P.parse_manifest(FIX / "echo"))
        with self.assertRaisesRegex(P.PluginError, ">= 60"):
            api.duty("tick", 30, lambda c: None)
        with self.assertRaisesRegex(P.PluginError, "does not declare"):
            api.duty("other", 60, lambda c: None)


class CliTest(PluginTestBase):
    def test_list_show_enable_disable_remove(self):
        src = self.plugin_copy("echo")
        os.chdir(self.root)
        self.addCleanup(os.chdir, "/")
        self.assertIn("no plugins installed", self.ak("plugin", "list")[1])
        with mock.patch.object(P, "_ask", return_value="echo"):
            code, out, err = self.ak("plugin", "add", str(src))
        self.assertEqual(code, 0, err)
        self.assertIn("enabled for: " + self.pid, out)
        out = self.ak("plugin", "list")[1]
        self.assertRegex(out, r"echo\s+0\.1\.0\s+on here")
        rows = json.loads(self.ak("plugin", "list", "--json")[1])
        self.assertEqual(rows[0]["name"], "echo")
        show = self.ak("plugin", "show", "echo")[1]
        self.assertIn("sha256:", show)
        self.assertIn("blocks: \\bak\\s+echo\\s+arm\\b", show)
        self.assertIn("add the command: ak echo", show)
        self.assertIn("disabled", self.ak("plugin", "disable", "echo")[1])
        self.assertRegex(self.ak("plugin", "list")[1], r"off here")
        self.assertIn("enabled", self.ak("plugin", "enable", "echo", "--all-projects")[1])
        self.assertIn("removed echo", self.ak("plugin", "remove", "echo")[1])
        self.assertEqual(self.ak("plugin", "show", "echo")[0], 1)

    def test_private_plugin_hides_summary(self):
        src = self.plugin_copy("echo")
        man = src / "ak-plugin.toml"
        man.write_text(man.read_text().replace("private = false", "private = true"))
        self.install(src)
        out = self.ak("plugin", "list")[1]
        self.assertIn("private", out)
        self.assertNotIn("Benign fixture", out)


class GuardProtectsPluginsTest(PluginTestBase):
    """Agent chats cannot install or change plugins, nor write the registry, code or config."""

    def bash(self, cmd):
        return guard.decide({"tool_name": "Bash", "cwd": str(self.root), "tool_input": {"command": cmd}},
                            guard.load_policy(self.root))

    def test_ak_plugin_changes_blocked_reads_allowed(self):
        for cmd in ("ak plugin add /tmp/x", "ak plugin add https://example.com/p.git --ref v1",
                    "ak plugin enable echo", "ak plugin remove echo", "ak plugin config echo set a 1",
                    "python3 -m agentrykit plugin add .", "git status && ak plugin enable echo --all-projects"):
            with self.subTest(cmd=cmd):
                self.assertIn("plugins is for the human", self.bash(cmd) or "")
        for cmd in ("ak plugin list", "ak plugin show echo", "ak plugin config echo get a",
                    "ak plugin config echo validate", "ak plugin disable echo"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(self.bash(cmd))

    def test_plugin_files_protected(self):
        files = (util.plugins_registry_path(), util.plugin_config_path("echo"), util.plugins_dir() / "echo" / "x.py")
        for f in files:
            with self.subTest(f=f):
                ev = {"tool_name": "Write", "cwd": str(self.root), "tool_input": {"file_path": str(f)}}
                self.assertIsNotNone(guard.decide(ev, guard.load_policy(self.root)))
                self.assertIsNotNone(self.bash(f"echo x > {f}"))
        self.assertIsNone(self.bash(f"cat {util.plugins_registry_path()}"))


class InvarianceTest(PluginTestBase):
    """No plugin, or AGENTRYKIT_NO_PLUGINS=1 with one installed, behaves as the base kit."""
    GUARD_CMDS = ("git status", "git push origin main", "ak echo arm", "ak echo hello", "npm test",
                  "gh issue comment 3 --body-file x.md", "rm -rf /", "cat .env", "ak plugin add /tmp/x")

    def snapshot(self):
        code, help_out, _ = self.ak("--help")
        pol = guard.load_policy(self.root)
        verdicts = [guard.decide({"tool_name": "Bash", "cwd": str(self.root), "tool_input": {"command": c}}, pol)
                    for c in self.GUARD_CMDS]
        cfg = {"limits": {"max_chats": 2}, "roles": {"developer": {"model": "opus"}}}
        try:
            acts = repr(D.decide(D.Inputs([], [], [], cfg)))
        except Exception as e:      # the shape of Inputs is A2's; only equality across states matters here
            acts = f"{type(e).__name__}"
        return help_out, verdicts, acts

    def test_help_matches_base_kit_apart_from_the_plugin_command(self):
        with mock.patch.object(logins, "_now", logins.OneLogin()):        # an add-on may word `ak lead` its own way
            _, help_out, _ = self.ak("--help")
        lines = [ln for ln in help_out.splitlines() if not ln.lstrip().startswith("plugin ")]
        self.assertEqual("\n".join(lines), HELP_BASE.read_text().rstrip("\n"),
                         "ak --help changed without a plugin (refresh tests/fixtures/help-base.txt only on purpose)")

    def test_no_registry_equals_installed_with_escape_hatch_equals_not_enabled(self):
        base = self.snapshot()
        self.install(self.plugin_copy("echo"))          # installed, not enabled here
        P.reset_cache()
        self.assertEqual(self.snapshot(), base)
        P.set_enabled("echo", True, self.pid)
        P.reset_cache()
        with mock.patch.dict(os.environ, {"AGENTRYKIT_NO_PLUGINS": "1"}):
            self.assertEqual(self.snapshot(), base)
        self.assertNotIn("echo_plugin", sys.modules)


if __name__ == "__main__":
    unittest.main()
