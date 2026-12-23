"""Home smoke: fake tmux + fake claude. `ak home` asks the name on first run, creates the
session with three panes running the right commands, and attaches on the second run."""
import json
import os
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import cli
from agentrykit import home as H
from agentrykit import launch as L
from agentrykit import registry as R

# Logs every call as one JSON line; has-session succeeds once new-session has run.
FAKE_TMUX = """#!{py}
import json, os, sys
d = os.environ["FAKE_TMUX_DIR"]
if sys.argv[1:2] == ["-u"]:      # launch.tmux always asks for UTF-8 (POW-12)
    del sys.argv[1]
open(os.path.join(d, "log"), "a").write(json.dumps(sys.argv[1:]) + "\\n")
cmd = sys.argv[1] if len(sys.argv) > 1 else ""
up = os.path.join(d, "up")
if cmd == "has-session":
    sys.exit(0 if os.path.exists(up) else 1)
if cmd == "new-session":
    open(up, "w").close()
if cmd == "kill-session" and os.path.exists(up):
    os.remove(up)
if "-P" in sys.argv:
    n = sum(1 for _ in open(os.path.join(d, "log")))
    print("%" + str(n))
"""


class HomeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name).resolve()
        self.t = t
        (t / "bin").mkdir()
        fake = t / "bin" / "tmux"
        fake.write_text(FAKE_TMUX.format(py=sys.executable))
        fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
        claude = t / "bin" / "claude"
        claude.write_text("#!/bin/sh\nexit 0\n")
        claude.chmod(0o755)
        (t / "cwd").mkdir()
        self.env = mock.patch.dict(os.environ, {
            "PATH": f"{t / 'bin'}:{os.environ['PATH']}", "FAKE_TMUX_DIR": str(t),
            "XDG_STATE_HOME": str(t / "state"), "XDG_CONFIG_HOME": str(t / "config"),
            "AGENTRYKIT_REGISTRY": str(t / "projects.toml"), "AGENTRYKIT_PROFILE": str(t / "profile.toml"),
            "CLAUDE_CONFIG_DIR": str(t / "claude")})
        self.env.start()
        for k in ("TMUX", "AGENTRYKIT_ROOT", "AGENTRYKIT_HOME", "AGENTRYKIT_ROLE"):
            os.environ.pop(k, None)
        self.cwd = os.getcwd()
        os.chdir(t / "cwd")

    def tearDown(self):
        for stop in H._hooks("stop"):      # `up` starts the real ticker and web page: stop them while their
            stop()                         # state dir (this test's XDG_STATE_HOME) is still the one in the env
        os.chdir(self.cwd)
        self.env.stop()
        self.tmp.cleanup()

    def calls(self):
        f = self.t / "log"
        return [json.loads(x) for x in f.read_text().splitlines()] if f.is_file() else []

    def test_first_run_creates_two_panes_then_attaches(self):
        with mock.patch("builtins.input", return_value="Asha") as ask:
            self.assertEqual(cli.main(["home", "up", "--no-attach"]), 0)
        ask.assert_called_once()
        self.assertIn("What should I call your assistant?", ask.call_args[0][0])
        self.assertEqual(R.home()["assistant_name"], "Asha")
        home = str(H.home_dir())
        self.assertTrue(Path(home).is_dir())
        new = [c for c in self.calls() if c[0] == "new-session"]
        self.assertEqual(len(new), 1)
        self.assertIn(H.SESSION, new[0])
        self.assertEqual(new[0][new[0].index("-c") + 1], home)
        self.assertEqual(new[0][-3:], ["launch", "main", "--here"])
        self.assertIn(f"AGENTRYKIT_HOME={home}", new[0])
        splits = [c for c in self.calls() if c[0] == "split-window"]
        self.assertEqual([c[-4:] for c in splits], [["home", "panel", "--watch", "5"]])
        # second run: the name is not asked again, nothing new is created, it attaches (switch inside tmux)
        os.environ["TMUX"] = "x"
        with mock.patch("builtins.input", side_effect=AssertionError("asked twice")):
            self.assertEqual(cli.main(["home"]), 0)
        self.assertEqual(sum(1 for c in self.calls() if c[0] == "new-session"), 1)
        self.assertEqual(self.calls()[-1][:3], ["switch-client", "-t", f"={H.SESSION}"])

    def test_empty_answer_takes_the_default(self):
        with mock.patch("builtins.input", return_value=""):
            H.up()
        self.assertEqual(H.assistant_name(), "Assistant")

    def test_rename_types_into_the_live_chat(self):
        with mock.patch("builtins.input", return_value="Asha"):
            H.up()
        from agentrykit import watcher as W
        typed = []
        with mock.patch.object(W, "type_message", side_effect=lambda p, t, **k: typed.append((p, t, k)) or ""):
            self.assertEqual(cli.main(["home", "rename", "Bo"]), 0)       # checked typing
        self.assertEqual(H.assistant_name(), "Bo")
        self.assertEqual(typed, [(f"={H.SESSION}:main.0", "/rename Bo", {"owner_asked": True})])
        self.assertNotEqual(cli.main(["home", "rename", 'a"b']), 0)

    def test_down_closes_the_session_and_calls_stop_hooks(self):
        with mock.patch("builtins.input", return_value="Asha"):
            H.up()
        stopped = []
        with mock.patch.object(H, "_hooks", lambda fn: [lambda: stopped.append(fn) or "ticker stopped"]):
            lines = H.down()
        self.assertEqual(stopped, ["stop"])
        self.assertIn(f"closed {H.SESSION}", lines)
        self.assertFalse(H.has_session())

    def test_main_chat_command(self):
        """`ak launch main --here` works with no project: cwd _home/, Bash+Read, guard `home`, no AGENTRYKIT_ROOT."""
        from agentrykit import profile as P
        P.save({"claude": {"config_dir": str(self.t / "claude")}})    # Home's chat runs on the profile's login
        H.set_name("Asha")
        os.environ["AGENTRYKIT_ROOT"] = "/somewhere"
        seen = {}
        with mock.patch("os.execvpe", lambda f, argv, env: seen.update(argv=argv, env=env)), \
                mock.patch.dict(os.environ, {"HOME": str(self.t)}):     # the account folder is under HOME
            self.assertEqual(cli.main(["launch", "main", "--here"]), 0)
        home = H.home_dir()
        argv, env = seen["argv"], seen["env"]
        self.assertEqual(os.getcwd(), str(home))
        for flag in ("--tools=Bash,Read", "--strict-mcp-config", "--dangerously-skip-permissions"):
            self.assertIn(flag, argv)
        self.assertEqual(argv[argv.index("--agent") + 1], "agentrykit-main")
        self.assertEqual(argv[argv.index("-n") + 1], "Asha")
        self.assertEqual(env["AGENTRYKIT_ROLE"], "main")
        self.assertEqual(env["AGENTRYKIT_HOME"], str(home))
        self.assertNotIn("AGENTRYKIT_ROOT", env)
        self.assertTrue(env["PATH"].startswith(str(home / "bin")))
        from agentrykit import guard
        self.assertTrue(guard.installed(home))
        agent = (home / ".claude" / "agents" / "agentrykit-main.md").read_text()
        self.assertIn("You are Asha", agent)
        self.assertNotIn("{{", agent)
        trusted = json.loads((self.t / "claude" / ".claude.json").read_text())["projects"]
        self.assertTrue(trusted[os.path.realpath(home)]["hasTrustDialogAccepted"])

    def test_bare_ak_in_the_home_folder_opens_home(self):
        # the full folder matrix is tests/test_launch_rule.py
        with mock.patch.object(H, "run_default", return_value=0) as run, mock.patch.object(sys, "argv", ["ak"]), \
                mock.patch.dict(os.environ, {"HOME": str(self.t / "cwd")}):
            self.assertEqual(cli.main(), 0)
        run.assert_called_once()

    def test_home_verbs_register_in_any_module_order(self):
        import argparse
        for web_first in (True, False):
            ap = argparse.ArgumentParser()
            sub = ap.add_subparsers(dest="cmd")
            other = lambda: H.home_subparsers(sub)[1].add_parser("web").set_defaults(func="web")
            if web_first:
                other()
            with mock.patch.object(H, "HOOKED", ()):      # the real web.register_home would add `web` too
                H.register(sub)
            if not web_first:
                other()
            self.assertIs(ap.parse_args(["home"]).func, H._cmd)
            self.assertEqual(ap.parse_args(["home", "web"]).func, "web")
            self.assertEqual(ap.parse_args(["home", "down"]).action, "down")


if __name__ == "__main__":
    unittest.main()
