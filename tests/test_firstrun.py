"""`ak setup`, one login and no add-ons; the add-ons and the person's own values come from local config."""
import contextlib
import io
import json
import os
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import cli, firstrun as F, home as H, launch as L, logins, profile as P, registry as R, roles


def fake_run(**out):
    """util.run with canned stdout per program; a program not named here is not installed."""
    def run(cmd, **kw):
        key = "auth" if cmd[1:2] == ["auth"] else cmd[0]
        return types.SimpleNamespace(returncode=0 if key in out else 127, stdout=out.get(key, ""), stderr="")
    return run


GOOD = {"git": "git version 2.43.0", "tmux": "tmux 3.4", "claude": "2.1.0", "auth": '{"loggedIn": true}'}


class Setup(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = Path(self.tmp.name)
        env = {"AGENTRYKIT_REGISTRY": str(d / "projects.toml"), "AGENTRYKIT_PROFILE": str(d / "profile.toml"),
               "AGENTRYKIT_ROLES_DIR": str(d / "roles"), "AGENTRYKIT_HOME": str(d / "_home")}
        p = mock.patch.dict(os.environ, env)
        p.start()
        os.environ.pop("CLAUDE_CONFIG_DIR", None)
        self.addCleanup(p.stop)
        self.dir = d

    def ak(self, *argv, tools=GOOD):
        out = io.StringIO()
        with mock.patch.object(F.util, "run", fake_run(**tools)), mock.patch.object(F, "guess_owner", lambda: "Sam"), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = cli.main(["setup", *argv])
        return rc, out.getvalue()

    def test_a_new_machine_with_one_login_is_ready_and_every_addon_is_off(self):
        rc, out = self.ak("--yes")
        self.assertEqual(rc, 0, out)
        self.assertIn("You are Sam; your assistant is Assistant.", out)
        self.assertEqual([n for n, on, _ in F.addons() if on], [])
        self.assertEqual(logins.get().resolve(P.load(), "", {}), str(Path.home() / ".claude"))    # a chat can start

    def test_a_project_set_up_before_the_sign_in_gets_the_login(self):
        """`ak init` first, then the sign-in: setup said Ready, and no chat of that project could start."""
        from agentrykit import account as A, config as C, util
        login = lambda name: A.configured(C.load(self.dir / name).data)
        own = {}
        logins.get().store_login(own, "/elsewhere")
        [(sec, body)] = own.items()
        [(key, value)] = body.items()
        for name in ("early", "own", "gone"):
            f = util.config_path(self.dir / name)
            f.parent.mkdir(parents=True)
            f.write_text(f'[project]\nname = "{name}"\n[lead]\nmode = "none"\n[roles.developer]\nkind = "team"\n'
                         + (f"[{sec}]\n{key} = {json.dumps(value)}\n" if name == "own" else ""))
            R.ensure(self.dir / name)
        util.config_path(self.dir / "gone").unlink()
        self.ak("--yes", tools={**GOOD, "auth": '{"loggedIn": false}'})
        self.assertEqual(login("early"), [])                                # not signed in yet
        rc, out = self.ak("--yes")
        self.assertEqual(rc, 0, out)
        self.assertIn("early was set up before you signed in", out)
        self.assertEqual(login("early"), A.configured(P.load()))
        self.assertEqual(login("own"), ["/elsewhere"])
        self.assertNotIn("was set up before", self.ak("--yes")[1])          # once

    def test_no_keeps_the_login_out(self):
        with mock.patch.object(F, "one_login", lambda: "~/.claude"), mock.patch("builtins.input", lambda _: "n"):
            self.assertEqual(F.choose_login(True), "")
        self.assertFalse(P.path().exists())

    def test_check_writes_nothing(self):
        self.assertEqual(self.ak("--check")[0], 0)
        self.assertFalse(P.path().exists())
        self.assertFalse((self.dir / "projects.toml").exists())

    def test_what_is_missing_is_named_with_its_fix(self):
        rc, out = self.ak("--yes", tools={"git": GOOD["git"], "claude": "2.1", "auth": '{"loggedIn": false}'})
        self.assertEqual(rc, 1)
        self.assertIn("apt install tmux / brew install tmux", out)
        self.assertIn("Not ready yet: tmux, claude login", out)

    def test_it_never_changes_an_answer_already_given(self):
        self.ak("--owner", "Robin", "--assistant", "Nova")
        self.ak("--yes")
        self.assertEqual((H.owner_name(), H.assistant_name()), ("Robin", "Nova"))

    def test_the_home_brief_has_the_owners_name_and_own_rules(self):
        self.ak("--owner", "Robin")
        (self.dir / "roles").mkdir()
        (self.dir / "roles" / "main.md").write_text("Never book travel.\n")
        text = H.agent_text("Nova")
        self.assertIn("You are Nova, Robin's Personal Assistant", text)
        self.assertTrue(text.endswith("## Robin's own rules\nNever book travel.\n"))
        self.assertNotIn("{{", text)

    def test_ardia_is_named_only_when_the_addon_is_on(self):
        ctx = {"owner": "Robin"}
        self.assertNotIn("rdia", H.agent_text("Nova") + roles.render(roles.safety(), ctx | roles.machine_context()))
        self.assertFalse((L.ensure_shim(self.dir / "st") / "ardia").exists())
        self.ak("--browser", "ardia")
        self.assertIn("Use only the Ardia browser", H.agent_text("Nova"))
        self.assertIn("Browser: Ardia only", roles.render(roles.safety(), ctx | roles.machine_context()))
        self.assertTrue((L.ensure_shim(self.dir / "st") / "ardia").exists())
        self.ak("--browser", "none")
        self.assertFalse((L.ensure_shim(self.dir / "st") / "ardia").exists())

    def test_a_language_is_one_line_in_each_brief(self):
        self.assertNotIn("Write to", H.agent_text("Nova"))
        R.set_home("language", "Hindi")
        self.assertIn("Write to the owner in Hindi.", H.agent_text("Nova"))

    def test_the_phone_and_slack_addons_show_when_set_up(self):
        (self.dir / "_home" / "slack-outbox").mkdir(parents=True)
        (self.dir / "_home" / "phone-watch").mkdir()
        (self.dir / "_home" / "phone-watch" / "devices.json").write_text(json.dumps({"devices": {}}))
        self.assertEqual([n for n, on, _ in F.addons() if on], ["Slack alerts", "phone watcher"])


if __name__ == "__main__":
    unittest.main()
