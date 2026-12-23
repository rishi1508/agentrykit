"""`.agentrykit/` stays on each laptop (never committed); the team shares AGENTRYKIT.md instead."""
import contextlib
import io
import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_init import NODE, Base, git, make_repo  # noqa: E402

from agentrykit import config as C  # noqa: E402
from agentrykit import doctor as DR  # noqa: E402
from agentrykit import init_wizard as W  # noqa: E402
from agentrykit import teamfile as TF  # noqa: E402
from agentrykit import trust  # noqa: E402
from agentrykit import util  # noqa: E402
from agentrykit.cli import main  # noqa: E402

TEAM = """# AgentryKit: acme-app

Shared setup.

## Project

- project.name: `acme-app`
- project.main_branch: `main`

## Commands

- commands.gate: `make check`
- commands.lint: `make lint`
- limits.max_chats: `9`

## Roles

- developer (cap 2)
- qa
- reviewer

## Rules

Never touch the payments folder.

## Conventions

Branches are named t<ticket>-<slug>.

## Who to ask

Sam knows the build.
"""


class ParseRenderTest(unittest.TestCase):
    def test_parse_reads_shared_keys_roles_and_rules_and_skips_personal_ones(self):
        tree, rules, warnings = TF.parse(TEAM)
        self.assertEqual(C._get_in(tree, "commands.gate"), "make check")
        self.assertEqual(C._get_in(tree, "commands.lint"), "make lint")
        self.assertEqual(tree["roles"], {"developer": {"cap": 2}, "qa": {}, "reviewer": {}})
        self.assertEqual(rules, "Never touch the payments folder.\n")
        self.assertIsNone(C._get_in(tree, "limits.max_chats", None))
        self.assertTrue(any("limits.max_chats" in w for w in warnings), warnings)

    def test_render_round_trips_and_keeps_the_teams_own_sections(self):
        tree, rules, _ = TF.parse(TEAM)
        C._set_in(tree, "commands.gate", "make test")
        text = TF.render(tree, rules, TEAM)
        self.assertIn("- commands.gate: `make test`", text)
        self.assertIn("Branches are named t<ticket>-<slug>.", text)
        self.assertIn("## Who to ask\n\nSam knows the build.", text)
        self.assertNotIn("max_chats", text)
        again, rules2, _ = TF.parse(text)
        self.assertEqual(again["roles"], tree["roles"])
        self.assertEqual(rules2, rules)
        self.assertEqual(TF.render(again, rules2, text), text, "a second render changes nothing")

    def test_never_shares_the_gate_result_or_personal_settings(self):
        tree = {"project": {"name": "acme-app", "user_type": "owner"}, "commands": {"gate": "make t",
                "gate_verified": "pass 3s"}, "limits": {"max_chats": 4}, "roles": {"developer": {}}}
        text = TF.render(tree, "")
        for leak in ("gate_verified", "user_type", "max_chats"):
            self.assertNotIn(leak, text)


class InitAndShareTest(Base):
    def test_init_is_local_only_and_share_writes_the_one_file_to_commit(self):
        root = make_repo(self.d / "acme", NODE)
        self.assertEqual(self.init(root, yes=True), 0, self.out)
        self.assertEqual(self.status(root), "", "the kit's folder never shows in git status")
        self.assertIn("ak share", self.out)
        self.assertEqual(TF.share(root)[0].split(":")[0], f"Wrote {TF.NAME}")
        self.assertEqual(self.status(root), f"?? {TF.NAME}\n")
        self.assertEqual(TF.share(root), [f"{TF.NAME} is up to date"])
        C.set_key(root, "commands.lint", "npm run lint -- --max-warnings 0")
        lines = TF.share(root)
        self.assertIn("Updated", lines[0])
        self.assertTrue(any("max-warnings" in x for x in lines), lines)

    def test_a_teammates_init_reads_the_shared_file_and_asks_before_running_its_commands(self):
        root = make_repo(self.d / "acme", {"AGENTRYKIT.md": TEAM, "Makefile": "check:\n\ttrue\n"})
        with mock.patch.dict(os.environ, {"AGENTRYKIT_TRUST": ""}), \
                mock.patch("agentrykit.owner.in_chat", return_value=False):
            self.assertEqual(self.init(root, yes=True), 0, self.out)
        c = self.cfg(root)
        self.assertEqual(c["commands"]["gate"], "make check")
        self.assertEqual(list(c["roles"])[:3], ["developer", "qa", "reviewer"])
        self.assertIn("payments folder", (util.kit_dir(root) / "rules.md").read_text())
        self.assertIn("prefilled from AGENTRYKIT.md", self.out)
        self.assertIn("limits.max_chats", self.out)
        self.assertEqual(self.verified, [], "someone else's gate never runs before `ak trust`")
        self.assertIn("not approved yet", c["commands"]["gate_verified"])
        self.assertEqual(self.status(root), "")

    def test_ak_share_command(self):
        root = make_repo(self.d / "acme", NODE)
        self.init(root, yes=True)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(main(["share", "--dir", str(root)]), 0)
        self.assertIn("Wrote AGENTRYKIT.md", out.getvalue())
        self.assertTrue(TF.path(root).is_file())
        bare = make_repo(self.d / "bare")
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(["share", "--dir", str(bare)]), 2)

    def test_share_is_in_the_palette(self):
        from agentrykit import boardpane
        src = Path(boardpane.__file__).read_text()
        self.assertIn('"share.write"', src)


class LegacyCommittedKitTest(Base):
    def test_a_committed_kit_folder_keeps_working_and_doctor_fix_untracks_it(self):
        root = make_repo(self.d / "acme", NODE)
        self.init(root, yes=True)
        git(root, "add", "-f", ".agentrykit")
        git(root, "commit", "-q", "-m", "old style")
        self.assertTrue(W.kit_tracked(root))
        self.assertEqual(self.init(root, yes=True), 0, self.out)
        self.assertIn("is committed in this repo", self.out)
        d = DR.Doctor(root, C.load(root))
        d.check_repo()
        i = next(i for i, c in enumerate(d.checks) if c.name == "kit folder")
        self.assertTrue(d.checks[i].fixable)
        self.assertIn("untracked", d.fixers[i]())
        self.assertEqual(W.kit_tracked(root), [])
        self.assertTrue(util.config_path(root).is_file(), "the files stay on disk")
        self.assertNotIn("??", self.status(root))


class BackgroundCheckTest(Base):
    def setUp(self):
        super().setUp()
        self.root = make_repo(self.d / "acme")
        self.init(self.root, yes=True, no_verify=True, set=W.parse_sets(["commands.gate=true"]))

    def test_runs_only_an_approved_gate(self):
        with mock.patch.dict(os.environ, {"AGENTRYKIT_TRUST": ""}), \
                mock.patch.object(W, "run_gate_check", return_value={"status": "pass"}) as run:
            trust._file(self.root).unlink(missing_ok=True)
            self.assertEqual(W._cmd_check_gate(self.root), 2)
            run.assert_not_called()
            trust.approve(self.root, C.parse_file(util.config_path(self.root)))
            self.assertEqual(W._cmd_check_gate(self.root), 0)
            run.assert_called_once()

    def test_skips_when_one_is_already_running(self):
        util.atomic_write(W.gate_check_file(self.root),
                          f'{{"status": "running", "gate": "true", "pid": {os.getpid()}, "at": {time.time()}}}')
        with mock.patch.dict(os.environ, {"AGENTRYKIT_TRUST": "all"}), \
                mock.patch.object(W, "run_gate_check") as run:
            self.assertEqual(W._cmd_check_gate(self.root), 0)
            run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
