"""Every team, login and plugin control is reachable from the settings screen (and the palette), keys only.

Model tests call the Settings model; the walk drives `ak settings` in a pseudo-terminal with arrow keys and
Enter only (P22-style), then reads the files back. Captures of the walk go to docs/captures/settings-*.txt."""
import contextlib
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent))

from plugin_helpers import PluginEnv  # noqa: E402

from agentrykit import dispatch as D  # noqa: E402
from agentrykit import logins  # noqa: E402
from agentrykit import palette as PL  # noqa: E402
from agentrykit import registry as G  # noqa: E402
from agentrykit import settings as S  # noqa: E402

KIT = Path(__file__).resolve().parent.parent
CFG = '[project]\nname = "acme-app"\n[roles.developer]\ncap = 2\n[roles.lead]\n[claude]\nconfig_dir = "/home/you/.claude-agents"\n'
DIR = "/home/you/.claude-agents"
DESKS = '[[desk]]\nname = "north"\n[[desk]]\nname = "south"\n'
LOGIN = logins.get().settings_page[0]       # the section about the Claude login


@contextlib.contextmanager
def env(cfg=CFG, plugin="office", config=DESKS):
    pe = PluginEnv(cfg)
    with tempfile.TemporaryDirectory() as d:
        extra = {"AGENTRYKIT_STATE_DIR": str(Path(d) / "state"), "AGENTRYKIT_ROOT": str(pe.root),
                 "AGENTRYKIT_REGISTRY": str(Path(d) / "cfg" / "projects.toml"),
                 "AGENTRYKIT_ROLES_DIR": str(Path(d) / "roles"), "XDG_STATE_HOME": str(Path(d) / "xstate"),
                 "AGENTRYKIT_NO_BROWSER": "1"}
        old = os.getcwd()
        try:
            with mock.patch.dict(os.environ, extra):
                os.chdir(pe.root)
                pe.install(plugin, config=config)
                yield pe
        finally:
            os.chdir(old)
            pe.cleanup()


def plugin_cfg(plugin: str = "office") -> str:
    from agentrykit import util
    return util.plugin_config_path(plugin).read_text()


class ModelTest(unittest.TestCase):
    def test_team_section_has_the_controls_and_the_windows(self):
        with env() as pe:
            m = S.Settings(pe.root)
            items = {it.key: it for it in m.items("team")}
            for k in ("team.start", "team.stop", "team.status", "lead.digest_minutes", "schedule.quiet_hours",
                      "web.open"):
                self.assertIn(k, items)
            self.assertEqual(items["lead.digest_minutes"].label, "Digest window (minutes)")
            self.assertNotIn("lead.digest_minutes", m.section_keys("other"))
            m.set_value("lead.digest_minutes", "30")
            self.assertEqual(m.cfg().get("lead.digest_minutes"), 30)

    def test_login_shows_its_status_and_pause_stops_dispatch_using_it(self):
        with env() as pe:
            m = S.Settings(pe.root)
            (row,) = [it for it in m.items(LOGIN) if it.kind == "account"]
            self.assertEqual((row.key, row.value), (DIR, "ready"))
            self.assertIn("paused", m.pause_account(DIR, True))
            self.assertEqual(m.account_status(DIR), "paused")
            self.assertTrue(D.load_limited(m._state()))
            self.assertEqual(m.account_actions(DIR)[0].label, "Resume")
            m.pause_account(DIR, False)
            self.assertEqual(m.account_status(DIR), "ready")
            self.assertFalse(D.load_limited(m._state()))

    def test_plugin_section_lists_its_settings_and_commands(self):
        with env() as pe:
            m = S.Settings(pe.root)
            (p,) = m.items("plugins")
            self.assertEqual(p.key, "office")
            items = {it.key: it for it in m.items("plugin:office")}
            self.assertEqual(items["office:lights.start"].value, "00:30")
            self.assertEqual(items["office:desk"].value, "2 entries")
            self.assertEqual(items["office:status"].label, "Run: ak office status")
            self.assertEqual(items["office:close"].value, "<entry>")
            m.set_plugin("office:lights.start", "01:00")
            self.assertIn('start = "01:00"', plugin_cfg())
            self.assertIn("back to its default", m.reset_plugin("office:lights.start"))
            self.assertNotIn("start", plugin_cfg())

    def test_palette_lists_every_team_control(self):
        with env():
            names = [e.name for e in PL.entries("Settings")]
            self.assertEqual(len(names), len(set(names)))
            for n in ("settings.do.team.start", "settings.do.team.stop", "settings.do.web.open",
                      "settings.do.home.up", "settings.do.home.down", "settings.digest"):
                self.assertIn(n, names)
            self.assertEqual(PL.search("digest")[0].name, "settings.digest")

    def test_open_web_never_puts_the_key_on_the_screen(self):
        with env() as pe:
            m = S.Settings(pe.root)
            info = {"pid": 1, "port": 4321, "key": "s3cret"}
            with mock.patch("agentrykit.web.start", return_value=info), \
                    mock.patch("agentrykit.web.is_agent", return_value=False):
                msg = m.open_web()
            self.assertIn("4321", msg)
            self.assertNotIn("s3cret", msg)


class WalkTest(unittest.TestCase):
    """Keys only, in a real pseudo-terminal: the P22-style walk of every control this ticket adds.
    `AK_WRITE_CAPTURES=1` saves what the screen showed to docs/captures/settings-<walk>.txt."""

    env = staticmethod(env)

    def walk(self, keys: list[str], name: str):
        with self.env() as pe:
            G.ensure(pe.root)
            self.m = S.Settings(pe.root)
            out = drive(pe.root, keys(self.m))
            if os.environ.get("AK_WRITE_CAPTURES"):
                (KIT / "docs" / "captures" / f"settings-{name}.txt").write_text(_screen(out) + "\n")
            yield pe, out

    @staticmethod
    def to(sid: str) -> list[str]:
        return [DOWN] * [s[0] for s in S.SECTIONS].index(sid) + [ENTER]

    @staticmethod
    def row(m, sid: str, key: str) -> list[str]:
        return [DOWN] * [it.key for it in m.items(sid)].index(key) + [ENTER]

    def test_team_digest_status_and_web_page(self):
        def keys(m):
            k = self.to("team") + self.row(m, "team", "lead.digest_minutes") + [CLR, "45", ENTER]
            k += [UP] * 20 + self.row(m, "team", "team.status") + [BACK]
            return k + [UP] * 20 + self.row(m, "team", "web.open") + ["q"]
        for pe, out in self.walk(keys, "team"):
            self.assertEqual(S.Settings(pe.root).cfg().get("lead.digest_minutes"), 45, _screen(out)[-1500:])
            self.assertIn("Team and schedule", out)
            self.assertIn("Team status: done", out)
            self.assertIn("web page", out)
            self.assertNotIn(os.environ.get("AK_TEST_NO_KEY", "?key="), out)

    def test_login_pause(self):
        def keys(m):
            return self.to(LOGIN) + self.row(m, LOGIN, DIR) + [ENTER, "q"]    # Pause
        for pe, out in self.walk(keys, "login"):
            self.assertEqual(S.Settings(pe.root).account_status(DIR), "paused", _screen(out)[-1500:])

    def test_plugin_setting_and_command(self):
        def keys(m):
            k = self.to("plugins") + [ENTER] + self.row(m, "plugin:office", "office:lights.start")
            k += [CLR, "01:15", ENTER]
            return k + [UP] * 20 + self.row(m, "plugin:office", "office:status") + [Wait("(Enter: back to settings)"), ENTER, "q"]
        for pe, out in self.walk(keys, "plugins"):
            from agentrykit import util
            self.assertIn('start = "01:15"', plugin_cfg(), _screen(out)[-1500:])
            ran = util.plugin_state_dir(pe.root, "office") / "ran.txt"
            self.assertEqual(ran.read_text(), "status\n", _screen(out)[-1500:])
            self.assertIn("ran ak office status", out)


class Wait(str):
    """In a key list: wait until the screen shows this text before typing on (leaving curses for a command
    drops keys typed ahead, so the walk types the next one only once the command asks for it)."""


def drive(root: Path, keys: list[str]) -> str:
    """test_settings.CursesSmokeTest.drive, plus Wait markers."""
    import fcntl
    import pty
    import select
    import struct
    import termios
    import time
    run = {**os.environ, "TERM": "xterm", "ESCDELAY": "25", "PYTHONPATH": str(KIT), "LINES": "40",
           "COLUMNS": "120"}
    pid, fd = pty.fork()
    if pid == 0:
        os.chdir(root)
        os.execvpe(sys.executable, [sys.executable, "-m", "agentrykit", "settings"], run)
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
    screen: list[str] = []
    deadline = time.monotonic() + 90

    def read_until(done) -> None:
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
        read_until(lambda text: "AgentryKit settings" in text)
        for k in keys:
            if isinstance(k, Wait):
                read_until(lambda text, k=k: k in text)
            else:
                os.write(fd, k.encode())
        read_until(lambda text: False)
        _, status = os.waitpid(pid, 0)
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)
    assert os.waitstatus_to_exitcode(status) == 0, "".join(screen)[-2000:]
    return "".join(screen)


DOWN, UP, ENTER, BACK, CLR = "\x1bOB", "\x1bOA", "\r", "\x1bOD", "\x15"


def _screen(raw: str) -> str:
    """The pty bytes as rough text (escape codes out), enough to read in a capture."""
    t = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b[()][A-Z0-9]|\x1b[=>]|\x1bO.", "\n", raw)
    return "\n".join(ln.rstrip() for ln in t.splitlines() if ln.strip())


if __name__ == "__main__":
    unittest.main()
