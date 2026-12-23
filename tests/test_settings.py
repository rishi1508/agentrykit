"""The settings model (load/edit/save/validate), `ak settings guide`, `ak roles edit --add`, the guard's
settings allow-list, and a scripted curses smoke test of the settings screen in a pseudo-terminal."""
import contextlib
import io
import os
import select
import sys
import tempfile
import time
import tomllib
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import config as C
from agentrykit import guard, logins
from agentrykit import registry as G
from agentrykit import settings as S
from agentrykit.cli import main

KIT = Path(__file__).resolve().parent.parent
CFG = """
[project]
name = "acme-app"
owner = "Sam"
[roles.lead]
kind = "solo"
[roles.developer]
cap = 2
merges = true
[roles.reviewer]
kind = "team"
"""


@contextlib.contextmanager
def project(config: str = CFG):
    with tempfile.TemporaryDirectory() as d:
        root = Path(d) / "acme"
        (root / ".agentrykit").mkdir(parents=True)
        (root / ".agentrykit" / "config.toml").write_text(config)
        env = {"AGENTRYKIT_ROLES_DIR": str(Path(d) / "user-roles"), "AGENTRYKIT_STATE_DIR": str(Path(d) / "state"),
               "AGENTRYKIT_ROOT": str(root), "AGENTRYKIT_REGISTRY": str(Path(d) / "cfg" / "projects.toml")}
        old = os.getcwd()
        with mock.patch.dict(os.environ, env):
            os.chdir(root)
            try:
                yield root
            finally:
                os.chdir(old)


def raw(root: Path) -> dict:
    return tomllib.loads((root / ".agentrykit" / "config.toml").read_text())


def run(*argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        code = main(list(argv))
    return code, out.getvalue()


class ModelTest(unittest.TestCase):
    def test_every_schema_key_and_role_key_is_in_exactly_one_section(self):
        with project() as root:
            m = S.Settings(root)
            seen: dict[str, str] = {}
            for sid, _, _ in S.SECTIONS:
                for k in m.section_keys(sid):
                    self.assertNotIn(k, seen, f"{k} in {sid} and {seen.get(k)}")
                    seen[k] = sid
            for k in C.SCHEMA:
                if not S.internal(k):
                    self.assertIn(k, seen)
            for r in ("assistant", "developer", "reviewer"):
                for k in C.ROLE_SCHEMA:
                    self.assertIn(f"roles.{r}.{k}", seen)
            self.assertEqual(seen["commands.gate"], "gate")
            self.assertEqual(seen["roles.developer.cap"], "caps")
            self.assertEqual(seen["roles.reviewer.model"], "models")
            self.assertEqual(seen["claude.config_dir"], logins.get().settings_page[0])

    def test_items_show_current_values_and_hints(self):
        with project() as root:
            m = S.Settings(root)
            caps = {it.key: it for it in m.items("caps")}
            self.assertEqual(caps["roles.developer.cap"].value, "2")
            self.assertEqual(caps["limits.max_chats"].value, "16")
            self.assertTrue(caps["limits.max_chats"].hint)
            models = {it.key: it for it in m.items("models")}
            self.assertEqual(models["roles.reviewer.model"].value, "(default: opus)")
            self.assertIn("sonnet", models["roles.reviewer.model"].choices)
            self.assertEqual(models["models.effort"].choices, C.EFFORTS)
            other = {it.key: it for it in m.items("other")}
            self.assertEqual(other["approvals.push"].choices, ("true", "false"))
            self.assertIn("only you can change", other["approvals.push"].hint)
            roles = {it.key: it.value for it in m.items("roles") if it.kind == "role"}
            self.assertEqual((roles["developer"], roles["qa"]), ("on", "off"))
            self.assertEqual(m.items("roles")[-1].kind, "new-role")
            inst = [it for it in m.items("instructions")]
            self.assertIn("developer", {it.key for it in inst})                # roles this project uses
            self.assertNotIn("qa", {it.key for it in inst})                    # the others: under "Add a role…"
            self.assertEqual(inst[-1].kind, "roles-link")
            self.assertEqual({it.value for it in inst if it.kind != "roles-link"}, {"default"})

    def test_set_validates_and_saves_and_reset_restores_the_default(self):
        with project() as root:
            m = S.Settings(root)
            self.assertEqual(m.set_value("limits.max_chats", "6"), "limits.max_chats = 6")
            self.assertEqual(raw(root)["limits"]["max_chats"], 6)
            self.assertEqual(m.set_value("roles.reviewer.model", "sonnet"), "roles.reviewer.model = sonnet")
            self.assertEqual(C.load(root).role("reviewer")["model"], "sonnet")
            before = (root / ".agentrykit" / "config.toml").read_text()
            for key, bad in (("limits.max_chats", "lots"), ("limits.max_chats", "0"), ("models.effort", "huge"),
                             ("roles.reviewer.model", "gpt 4")):
                with self.assertRaises(C.ConfigError, msg=key):
                    m.set_value(key, bad)
            self.assertEqual((root / ".agentrykit" / "config.toml").read_text(), before)
            self.assertIn("back to its default", m.reset("limits.max_chats"))
            self.assertNotIn("max_chats", raw(root).get("limits", {}))
            self.assertIn("already", m.reset("limits.max_chats"))

    def test_home_section_edits_the_registry_home_table(self):
        with project():
            m = S.Settings(None)
            self.assertEqual([s[0] for s in m.sections()], ["home"])
            items = {it.key: it for it in m.items("home")}
            self.assertEqual(set(items), {f"home.{k}" for k in G.HOME_FIELDS} | {"web.open", "home.up", "home.down"})
            self.assertEqual(items["home.assistant_name"].value, "(not asked yet)")
            self.assertEqual(items["home.max_chats"].value, "16 (default)")
            self.assertIn("[80-85]", items["home.pace_target_pct"].hint)
            self.assertEqual(m.set_value("home.assistant_name", " Asha "), "home.assistant_name = Asha")
            self.assertEqual(m.set_value("home.max_chats", "3"), "home.max_chats = 3")
            self.assertEqual(G.home(), {"assistant_name": "Asha", "max_chats": 3})
            self.assertEqual({it.key: it.value for it in m.items("home")}["home.max_chats"], "3")
            before = G.path().read_text()
            for key, bad in (("home.max_chats", "0"), ("home.max_chats", "lots"), ("home.pace_target_pct", "90"),
                             ("home.web_port", "70000"), ("home.tick_sec", "1"), ("home.assistant_name", 'a"b'),
                             ("home.nosuch", "1")):
                with self.assertRaises(G.RegistryError, msg=key):
                    m.set_value(key, bad)
            self.assertEqual(G.path().read_text(), before)
            self.assertEqual(oct(G.path().stat().st_mode & 0o777), "0o600")
            self.assertIn("back to its default", m.reset("home.max_chats"))
            self.assertIn("already", m.reset("home.max_chats"))
            self.assertEqual(G.home_value("max_chats"), 16)

    def test_this_project_registers_then_sets_priority_and_pause(self):
        with project() as root:
            m = S.Settings(root)
            self.assertEqual([s[0] for s in m.sections()][-2:], ["project", "home"])
            (it,) = m.items("project")
            self.assertEqual(it.kind, "register")
            self.assertIn("registered acme", m.register())
            self.assertIn("already registered", m.register())
            items = {i.key: i for i in m.items("project")}
            self.assertEqual((items["registry.priority"].value, items["registry.paused"].value), ("normal", "false"))
            self.assertEqual(items["registry.priority"].choices, G.PRIORITIES)
            self.assertIn("priority high", m.set_value("registry.priority", "high"))
            self.assertIn("paused", m.set_value("registry.paused", "true"))
            (p,) = G.load()
            self.assertEqual((p.priority, p.paused), ("high", True))
            with self.assertRaises(G.RegistryError):
                m.set_value("registry.priority", "urgent")
            with self.assertRaises(ValueError):
                m.set_value("registry.paused", "maybe")
            m.reset("registry.priority")
            self.assertIn("resumed", m.reset("registry.paused"))
            (p,) = G.load()
            self.assertEqual((p.priority, p.paused), ("normal", False))
            self.assertEqual(raw(root).get("home"), None)    # nothing leaks into the project config

    def test_roles_on_off_new_and_preferences(self):
        with project() as root:
            m = S.Settings(root)
            self.assertIn("qa on", m.toggle_role("qa"))
            self.assertIn("qa", raw(root)["roles"])
            self.assertEqual(m.toggle_role("qa"), "qa off")
            self.assertNotIn("qa", raw(root)["roles"])
            with self.assertRaises(ValueError):
                m.toggle_role("assistant")   # the top chat
            self.assertIn("made docs", m.new_role("docs", "developer"))
            self.assertIn("docs", raw(root)["roles"])
            self.assertTrue((root / ".agentrykit" / "roles" / "docs.md").is_file())
            with self.assertRaises(ValueError):
                m.new_role("Bad Name")
            self.assertIn("project layer", m.add_preference("reviewer", "Request changes when a path has no test"))
            self.assertEqual(m.add_preference("reviewer", "Request changes when a path has no test"), "already there")
            text = (root / ".agentrykit" / "roles" / "reviewer.md").read_text()
            self.assertIn("## My preferences\n- Request changes when a path has no test", text)
            inst = {it.key: it.value for it in m.items("instructions")}
            self.assertEqual(inst["reviewer"], "default + your additions (this project)")
            self.assertIn("ak roles diff", "ak " + " ".join(m.role_actions("reviewer")[7][2][:2]) + " reviewer")

    def test_cli_runs_the_real_roles_command(self):
        with project() as root:
            m = S.Settings(root)
            m.add_preference("developer", "Keep diffs small")
            out = m.cli(["roles", "show", "developer", "--layers"])
            self.assertIn("preferences (1 lines)", out)
            self.assertIn("removed", m.cli(["roles", "reset", "developer", "--project"]))


class CliTest(unittest.TestCase):
    def test_guide_names_the_owner_and_the_commands(self):
        with project():
            code, out = run("settings", "guide")
        self.assertEqual(code, 0)
        self.assertIn("when Sam asks", out)
        for cmd in ("ak roles enable qa", "ak roles disable growth", "ak roles set developer cap 3",
                    "ak roles edit reviewer --add", "ak config show", "ak roles set docs model sonnet"):
            self.assertIn(cmd, out)

    def test_settings_needs_a_terminal(self):
        with project(), mock.patch.object(sys.stdin, "isatty", return_value=False):
            code, out = run("settings")
        self.assertEqual(code, 2)
        self.assertIn("needs a terminal", out)

    def test_roles_edit_add_appends_without_an_editor(self):
        with project() as root:
            code, out = run("roles", "edit", "reviewer", "--add", "Be strict about tests")
            self.assertEqual(code, 0, out)
            code, out = run("roles", "edit", "all", "--add", "Reply in short sentences", "--user")
            self.assertEqual(code, 0, out)
            self.assertIn("- Be strict about tests", (root / ".agentrykit/roles/reviewer.md").read_text())
            self.assertIn("- Reply in short sentences",
                          (Path(os.environ["AGENTRYKIT_ROLES_DIR"]) / "_all.md").read_text())
            code, out = run("roles", "edit", "nosuch", "--add", "x")
            self.assertEqual(code, 2)

    def test_no_args_shows_the_hint(self):
        code, out = run()
        self.assertIn(S.HINT, out)


class GuardTest(unittest.TestCase):
    def policy(self, role, **ap):
        p = guard.load_policy(None)
        p["role"] = role
        p["approvals"].update(ap)
        return p

    def check(self, cmd, role, **ap):
        return guard.check_bash(cmd, "/tmp", None, self.policy(role, **ap))

    def test_lead_may_run_the_settings_commands(self):
        for cmd in ("ak roles enable qa", "ak roles disable growth", "ak roles new docs --from developer",
                    "ak roles set developer cap 3", "ak roles edit reviewer --add 'be strict'",
                    "ak roles reset reviewer", "ak config set models.default sonnet", "ak config unset limits.max_chats",
                    'ak config set commands.gate "npm test"', "ak config show", "ak roles diff reviewer --ack"):
            self.assertIsNone(self.check(cmd, "lead"), cmd)

    def test_lead_may_not_loosen_the_guard(self):
        # guard.* and approvals.settings are the top chat's and the lead's too
        for cmd in ("ak config set approvals.push false", "ak config unset approvals.deploy",
                    "ak config set approvals.messages false", "ak config set launch.permission_mode default",
                    "ak config set commands.deploy 'make ship'", "ak config set merge.push true",
                    "ak config set foo.bar 1 --force", "python3 -m agentrykit config set approvals.tag false"):
            self.assertIsNotNone(self.check(cmd, "lead"), cmd)

    def test_workers_may_not_change_settings_but_may_read_them(self):
        for cmd in ("ak roles enable qa", "ak config set limits.max_chats 9", "ak roles set developer cap 9",
                    "ak roles edit developer --add x"):
            self.assertIn("for the top chat", self.check(cmd, "developer"), cmd)
        for cmd in ("ak config show", "ak config get limits.max_chats", "ak roles list", "ak roles show qa",
                    "ak settings guide"):
            self.assertIsNone(self.check(cmd, "developer"), cmd)

    def test_human_terminal_and_settings_approval_off_are_untouched(self):
        self.assertIsNone(self.check("ak config set approvals.push false", ""))
        self.assertIsNone(self.check("ak roles enable qa", "developer", settings=False))

    def test_everything_else_is_still_blocked_for_the_lead(self):
        self.assertIsNotNone(self.check("ak config set limits.max_chats 3 && git push", "lead"))
        self.assertIsNotNone(self.check("echo x > .agentrykit/config.toml", "lead"))


@unittest.skipUnless(hasattr(os, "fork"), "needs a pseudo-terminal")
class CursesSmokeTest(unittest.TestCase):
    """Drive `ak settings` in a real pseudo-terminal with arrow keys, then read the config back."""

    def drive(self, root: Path, keys: list[str], drop: tuple = ()) -> str:
        import fcntl
        import pty
        import struct
        import termios
        env = {**os.environ, "TERM": "xterm", "ESCDELAY": "25", "PYTHONPATH": str(KIT), "LINES": "40",
               "COLUMNS": "120"}
        for k in drop:
            env.pop(k, None)
        pid, fd = pty.fork()
        if pid == 0:   # child: the settings screen
            os.chdir(root)
            os.execvpe(sys.executable, [sys.executable, "-m", "agentrykit", "settings"], env)
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
        screen: list[str] = []
        deadline = time.monotonic() + 90      # a hang fails the test; a slow machine only makes it take longer

        def read_until(done) -> None:
            """Read the child's output until `done(text so far)` is true or it exits. No quiet-period guesses:
            under load a quiet gap means "not yet", not "finished" (the ~55-load flake, review 1.8)."""
            while not done("".join(screen)):
                if time.monotonic() > deadline:
                    raise AssertionError("settings screen timed out:\n" + "".join(screen)[-2000:])
                if select.select([fd], [], [], 0.1)[0]:
                    try:
                        data = os.read(fd, 65536)
                    except OSError:
                        return
                    if not data:
                        return
                    screen.append(data.decode(errors="ignore"))
        try:
            read_until(lambda text: "AgentryKit settings" in text or "Home (all projects)" in text)  # curses is up
            for k in keys:       # the pty queues them; curses reads them in order once it is ready
                os.write(fd, k.encode())
            read_until(lambda text: False)          # until the child closes the terminal on `q`
            _, status = os.waitpid(pid, 0)
        finally:
            with contextlib.suppress(OSError):
                os.close(fd)
        self.assertEqual(os.waitstatus_to_exitcode(status), 0, "".join(screen)[-2000:])
        return "".join(screen)

    def test_change_a_cap_turn_a_role_on_and_pick_a_model(self):
        down, up, enter, back = "\x1bOB", "\x1bOA", "\r", "\x1bOD"
        with project() as root:
            m = S.Settings(root)
            sids = [s[0] for s in S.SECTIONS]
            caps = [it.key for it in m.items("caps")]
            roles = [it.key for it in m.items("roles")]
            models = [it.key for it in m.items("models")]
            pick = list(m.items("models")[models.index("roles.reviewer.model")].choices)
            keys = [down] * sids.index("caps") + [enter] + [down] * caps.index("limits.max_chats") + [enter]
            keys += ["\x7f", "\x7f", "3", enter, back]                          # 16 -> 3
            keys += [up] * sids.index("caps") + [enter] + [down] * roles.index("qa") + [enter, back]   # qa on
            keys += [down] * sids.index("models") + [enter] + [down] * models.index("roles.reviewer.model") + [enter]
            keys += [down] * pick.index("sonnet") + [enter]                # reviewer -> sonnet
            keys += ["q"]
            out = self.drive(root, keys)
            data = raw(root)
        self.assertIn("AgentryKit settings", out)
        self.assertEqual(data["limits"]["max_chats"], 3)
        self.assertIn("qa", data["roles"])
        self.assertEqual(data["roles"]["reviewer"]["model"], "sonnet")
        self.assertIn("roles.reviewer.model = sonnet", out)

    def test_outside_a_project_it_opens_the_home_section(self):
        down, enter = "\x1bOB", "\r"
        with project() as root:
            empty = root.parent / "elsewhere"
            empty.mkdir()
            keys = list(G.HOME_FIELDS)
            ks = [down] * keys.index("max_chats") + [enter, "\x15", "3", enter]
            ks += ["q"]
            out = self.drive(empty, ks, drop=("AGENTRYKIT_ROOT",))
            self.assertEqual(G.home(), {"max_chats": 3})
        self.assertIn("Home (all projects)", out)
        self.assertIn("home.max_chats: 16", out)    # the typed line starts from the current value

    def test_this_project_pause_from_the_menu(self):
        down, enter, back = "\x1bOB", "\r", "\x1bOD"
        with project() as root:
            G.ensure(root)
            sids = [s[0] for s in S.SECTIONS]
            keys = [down] * sids.index("project") + [enter, down, down, enter, "\x1bOA", enter, "q"]   # paused -> true (row 1: rename)
            out = self.drive(root, keys)
            (p,) = G.load()
        self.assertTrue(p.paused, out[-1500:])

    def test_a_refused_value_is_shown_and_not_saved(self):
        down, enter = "\x1bOB", "\r"
        with project() as root:
            m = S.Settings(root)
            sids = [s[0] for s in S.SECTIONS]
            caps = [it.key for it in m.items("caps")]
            keys = [down] * sids.index("caps") + [enter] + [down] * caps.index("limits.max_chats") + [enter]
            keys += ["\x7f", "\x7f", "0", enter, "q"]
            out = self.drive(root, keys)
            self.assertNotIn("max_chats", raw(root).get("limits", {}))
        self.assertIn("not changed", out)


if __name__ == "__main__":
    unittest.main()


class ReadableScreenTest(unittest.TestCase):
    """Plain labels, visible defaults, no kit-written keys, honest timing, light terminals."""

    def test_labels_are_words_and_the_key_moves_to_the_hint(self):
        with project() as root:
            m = S.Settings(root)
            caps = {it.key: it for it in m.items("caps")}
            self.assertEqual(caps["limits.max_chats"].label, "Max chats")
            self.assertIn("limits.max_chats", caps["limits.max_chats"].hint)
            self.assertEqual(caps["roles.developer.cap"].label, "developer: cap")
            other = {it.key: it for it in m.items("other")}
            self.assertEqual(other["approvals.push"].label, "Approvals: push")
            for sid, _, _ in S.SECTIONS:
                for it in m.items(sid):
                    if it.kind == "field":
                        self.assertNotEqual(it.label, it.key)

    def test_every_field_says_its_default_and_whether_it_is_in_use(self):
        with project() as root:
            m = S.Settings(root)
            caps = {it.key: it for it in m.items("caps")}
            self.assertTrue(caps["limits.max_chats"].unset)
            self.assertEqual(caps["limits.max_chats"].default, "16")
            self.assertFalse(caps["roles.developer.cap"].unset)
            self.assertEqual(S.row_value(caps["limits.max_chats"]), "16  (default)")
            self.assertEqual(S.row_value(caps["roles.developer.cap"]), "2")
            m.set_value("limits.max_chats", "3")
            it = {i.key: i for i in m.items("caps")}["limits.max_chats"]
            self.assertFalse(it.unset)
            self.assertIn("default 16", it.hint)
            self.assertEqual(S.row_value(it), "3")

    def test_keys_the_kit_writes_itself_are_not_on_the_screen(self):
        with project() as root:
            m = S.Settings(root)
            shown = {it.key for sid, _, _ in S.SECTIONS for it in m.items(sid)}
            for k in ("kit.config_version", "system.os", "system.cores", "system.ram_gb", "commands.gate_verified"):
                self.assertNotIn(k, shown)
            self.assertIn("commands.gate", shown)

    def test_the_title_says_when_a_change_is_in_use(self):
        self.assertNotIn("apply at once", S.TITLE)
        self.assertIn("saved at once", S.TITLE)
        self.assertIn("minute", S.TITLE)
        self.assertNotIn("apply at once", Path(S.__file__).read_text())

    def test_the_screen_keeps_the_terminals_own_colours(self):
        import curses
        with mock.patch.object(curses, "use_default_colors") as use, mock.patch.object(curses, "curs_set"):
            S.Screen(mock.Mock(), S.Settings(None))
        use.assert_called_once()
