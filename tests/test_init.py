"""`ak init` asks 0-2 questions, writes a local config (never committed), checks the gate off the
init path, re-runs cleanly."""
import contextlib
import io
import json
import os
import shutil
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import config as C
from agentrykit import detect as D
from agentrykit import init_wizard as W
from agentrykit import profile as P
from agentrykit import util

F = D.Found
MACHINE = {"system.os": F("linux", "t"), "system.cores": F(8, "t"), "system.ram_gb": F(31.0, "t"),
           "tools.git": F("git 2.43", "t"), "tools.tmux": F("tmux 3.4", "t"), "tools.claude": F("1.0", "t")}


def git(root: Path, *args: str) -> str:
    return util.run(["git", "-C", str(root), "-c", "user.email=a@example.invalid", "-c", "user.name=Sam Lee", *args],
                    check=True).stdout.strip()


def make_repo(root: Path, files: dict[str, str] | None = None, commit: bool = True) -> Path:
    util.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
    git(root, "config", "user.name", "Sam Lee")
    git(root, "config", "user.email", "a@example.invalid")
    for name, text in (files or {}).items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    if commit:
        git(root, "add", "-A")
        git(root, "commit", "-q", "--allow-empty", "-m", "start")
    return root


NODE = {"package.json": json.dumps({"name": "acme-app", "scripts": {"test": "vitest run", "lint": "eslint ."},
                                    "devDependencies": {"vitest": "1"}}),
        "package-lock.json": "{}",
        ".github/workflows/ci.yml": "on: [push, pull_request]\njobs:\n  t:\n    steps:\n      - run: npm ci\n"
                                    "      - run: npm run lint\n      - run: npm test\n"}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {"AGENTRYKIT_STATE_DIR": str(self.d / "state"),
                                                "AGENTRYKIT_PROFILE": str(self.d / "cfg" / "profile.toml"),
                                                "TZ": "Europe/Berlin"})
        self.env.start()
        self.verified = []

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def fake_verify(self, status="pass", secs=42.0):
        def run(root, setup, gate, timeout):
            self.verified.append(gate)
            return status, secs, "/x/init-gate.log"
        return run

    def init(self, root, answers=(), interactive=False, verify=None, **flags):
        it = iter(answers)
        self.asked = []

        self.asked_after = []        # the end-of-init questions (commit, sample ticket): answered from `after`
        after = dict(flags.pop("after", {}))

        def inp(q):
            for start in (getattr(W, "Q_COMMIT", None), getattr(W, "Q_SAMPLE", None)):
                if start and q.startswith(start):
                    self.asked_after.append(q)
                    return after.get(start, "")
            self.asked.append(q)
            return next(it)
        lines = []
        rc = W.run_init(root, interactive=interactive, flags=flags, inp=inp, out=lines.append, machine=MACHINE,
                        verify=verify or self.fake_verify(), home=self.d / "home")
        self.out = "\n".join(str(x) for x in lines)
        return rc

    def cfg(self, root):
        return tomllib.loads(util.config_path(root).read_text())

    def status(self, root):
        return util.run(["git", "-C", str(root), "status", "--porcelain"]).stdout


class InitTest(Base):
    def test_no_tests_proposes_build_and_lint_and_says_the_gate_is_the_safety_net(self):
        pkg = {"name": "acme-app", "scripts": {"lint": "eslint .", "build": "vite build"}}
        root = make_repo(self.d / "nt", {"package.json": json.dumps(pkg)})
        self.assertEqual(self.init(root, yes=True), 0, self.out)
        self.assertEqual(self.cfg(root)["commands"]["gate"], "npm run lint && npm run build")
        self.assertIn("No tests found", self.out)
        self.assertIn("safety net", self.out)
        self.assertLessEqual(len(self.out.splitlines()), W.MAX_LINES, self.out)

    def test_yes_on_node_asks_nothing_and_writes_valid_config(self):
        root = make_repo(self.d / "acme", NODE)
        self.assertEqual(self.init(root, yes=True), 0, self.out)
        self.assertEqual(self.asked, [])
        c = self.cfg(root)
        self.assertEqual(c["commands"]["gate"], "npm run lint && npm test")
        self.assertEqual(W.gate_check(root, c["commands"]["gate"])["status"], "pass")
        self.assertIn("gate check pass 42s", self.out)
        self.assertEqual(c["project"]["user_type"], "solo")
        self.assertEqual(list(c["roles"]), ["assistant", "developer", "reviewer"])
        self.assertEqual(C.validate(C.load(root))[0], [])
        self.assertLessEqual(len(self.out.splitlines()), W.MAX_LINES, self.out)
        self.assertEqual(git(root, "log", "-1", "--format=%s"), "start", "init never commits")
        self.assertEqual(self.status(root), "")
        exclude = Path(git(root, "rev-parse", "--absolute-git-dir")) / "info" / "exclude"
        self.assertIn(W.EXCLUDE_LINE, exclude.read_text())
        self.assertIn(W.KIT_EXCLUDE_LINE, exclude.read_text())
        self.assertIn("ak share", self.out)
        self.assertTrue(P.path().is_file())
        self.assertEqual(P.load()["project"]["user_type"], "solo")

    def test_owner_gets_assistant_even_with_a_solo_profile(self):
        P.save({"project": {"user_type": "solo"}, "roles": {"lead": {}, "developer": {}, "reviewer": {}}})
        root = make_repo(self.d / "acme", NODE)
        self.assertEqual(self.init(root, yes=True, set={"project": {"user_type": "owner"}}), 0, self.out)
        self.assertEqual(list(self.cfg(root)["roles"]), ["assistant", "lead", "developer", "reviewer"])
        self.assertIn("assistant", self.out)

    def test_profile_present_terminal_asks_nothing(self):
        P.save({"project": {"user_type": "lead", "owner": "Sam"}, "report": {"style": "short"}})
        root = make_repo(self.d / "acme", NODE)
        self.assertEqual(self.init(root, interactive=True), 0, self.out)
        self.assertEqual(self.asked, [])
        self.assertEqual(self.cfg(root)["report"]["style"], "short")
        self.assertEqual(self.cfg(root)["project"]["user_type"], "lead")

    def test_no_profile_clear_gate_one_question(self):
        root = make_repo(self.d / "acme", NODE)
        self.assertEqual(self.init(root, answers=["lead qa", ""], interactive=True), 0, self.out)
        self.assertEqual(len(self.asked), 2, self.asked)       # one question: toggle, then Enter accepts
        self.assertTrue(all(q.startswith(W.Q_ROLES) for q in self.asked), self.asked)
        self.assertIn("[developer, reviewer, assistant]", self.asked[0])
        c = self.cfg(root)
        self.assertEqual(c["project"]["user_type"], "owner")    # an assistant above a lead: you talk only to it
        self.assertEqual(list(c["roles"]), ["lead", "developer", "reviewer", "assistant", "qa"])
        self.assertEqual(P.load()["roles"]["enabled"], ["lead", "developer", "reviewer", "assistant", "qa"])

    def test_roles_picker_enter_accepts_the_defaults_and_lead_stays(self):
        root = make_repo(self.d / "acme", NODE)
        self.assertEqual(self.init(root, answers=["assistant 99", "4", ""], interactive=True), 0, self.out)
        self.assertEqual(len(self.asked), 3, self.asked)
        self.assertIn("always runs", self.out)
        self.assertIn("unknown: 99", self.out)
        c = self.cfg(root)
        self.assertEqual((c["project"]["user_type"], list(c["roles"])), ("solo", ["developer", "reviewer", "assistant"]))
        self.assertEqual(P.load()["roles"]["enabled"], ["developer", "reviewer", "assistant"])
        # the saved choice is the next project's default, and nothing is asked there
        P.set_key("roles.enabled", "lead,developer,qa")
        root2 = make_repo(self.d / "b", NODE)
        self.assertEqual(self.init(root2, interactive=True), 0, self.out)
        self.assertEqual(self.asked, [])
        self.assertEqual(list(self.cfg(root2)["roles"]), ["assistant", "developer", "qa"])   # solo: lead -> assistant

    def test_roles_flag_skips_the_question_and_becomes_the_default(self):
        root = make_repo(self.d / "acme", NODE)
        sets = {"roles": ["lead", "developer", "ops"]}
        self.assertEqual(self.init(root, interactive=True, set=sets, save_roles=True), 0, self.out)
        self.assertEqual(self.asked, [])
        self.assertEqual(list(self.cfg(root)["roles"]), ["assistant", "developer", "ops"])   # solo: lead -> assistant
        self.assertEqual(P.load()["roles"]["enabled"], ["assistant", "developer", "ops"])
        root2 = make_repo(self.d / "b", NODE)
        self.init(root2, yes=True, set={"roles": ["lead", "developer", "qa"]}, save_roles=True)
        self.assertEqual(P.load()["roles"]["enabled"], ["assistant", "developer", "qa"])
        self.assertIn("default for the next project", self.out)

    def test_no_profile_empty_repo_two_questions(self):
        root = make_repo(self.d / "acme")
        self.assertEqual(self.init(root, answers=["make check", ""], interactive=True), 0, self.out)
        self.assertEqual(len(self.asked), 2, self.asked)
        self.assertIn(W.Q_GATE, self.asked[0])
        c = self.cfg(root)
        self.assertEqual((c["commands"]["gate"], c["project"]["user_type"]), ("make check", "solo"))
        self.assertEqual(self.verified, ["make check"])

    def test_second_run_no_changes(self):
        root = make_repo(self.d / "acme", NODE)
        self.init(root, yes=True)
        before = util.config_path(root).read_bytes()
        head = git(root, "rev-parse", "HEAD")
        self.verified.clear()
        self.assertEqual(self.init(root, interactive=True), 0, self.out)
        self.assertIn("no changes", self.out)
        self.assertEqual(self.asked, [])
        self.assertEqual(self.verified, [])
        self.assertEqual(util.config_path(root).read_bytes(), before)
        self.assertEqual(git(root, "rev-parse", "HEAD"), head)

    def test_member_path_writes_nothing_in_repo(self):
        root = make_repo(self.d / "acme", NODE)
        self.init(root, yes=True)
        shutil.rmtree(self.d / "state")
        self.verified.clear()
        self.assertEqual(self.init(root, interactive=True), 0, self.out)
        self.assertIn("Joined acme:", self.out)
        self.assertEqual((self.asked, self.verified), ([], []))
        self.assertEqual(self.status(root), "")
        self.assertTrue((self.d / "state").is_dir())

    def test_print_writes_nothing(self):
        root = make_repo(self.d / "acme", NODE)
        self.assertEqual(self.init(root, yes=True, print=True), 0)
        self.assertIn("[commands]", self.out)
        self.assertFalse(util.kit_dir(root).exists())
        self.assertFalse(P.path().exists())
        self.assertEqual(self.verified, [])

    def test_no_git_or_no_commit(self):
        plain = self.d / "plain"
        plain.mkdir()
        self.assertEqual(self.init(plain, yes=True), 2)
        self.assertIn("git init", self.out)
        bare = make_repo(self.d / "new", commit=False)
        self.assertEqual(self.init(bare, yes=True), 2)
        self.assertIn("no commits", self.out)

    def test_unsafe_gate_skipped_and_failing_gate_recorded(self):
        root = make_repo(self.d / "acme")
        self.assertEqual(self.init(root, yes=True, set=W.parse_sets(["commands.gate=make test && make deploy-prod"])), 0)
        self.assertTrue(self.cfg(root)["commands"]["gate_verified"].startswith("skipped (unsafe"))
        self.assertEqual(self.verified, [])
        root2 = make_repo(self.d / "b")
        rc = self.init(root2, yes=True, set=W.parse_sets(["commands.gate=make test"]), verify=self.fake_verify("fail"))
        self.assertEqual(rc, 0, "a failing gate never fails init; doctor and the first merge show it")
        self.assertEqual(W.gate_check(root2, "make test")["status"], "fail")
        self.assertIn("gate check fail", self.out)
        root3 = make_repo(self.d / "c")
        self.init(root3, yes=True, no_verify=True, set=W.parse_sets(["commands.gate=make test"]))
        self.assertEqual(self.cfg(root3)["commands"]["gate_verified"], "skipped (--no-verify)")
        self.assertEqual(self.status(root3), "")

    def test_never_commits_and_leaves_staged_changes_alone(self):
        root = make_repo(self.d / "acme", NODE)
        (root / "x.txt").write_text("x")
        git(root, "add", "x.txt")
        self.init(root, yes=True)
        self.assertEqual(git(root, "log", "-1", "--format=%s"), "start")
        self.assertEqual(self.status(root), "A  x.txt\n")

    def test_background_check_is_started_not_awaited(self):
        root = make_repo(self.d / "acme", NODE)
        lines = []
        with mock.patch.object(W, "start_gate_check") as start:
            rc = W.run_init(root, interactive=False, flags={"yes": True}, inp=lambda q: "", out=lines.append,
                            machine=MACHINE, home=self.d / "home")
        self.assertEqual(rc, 0)
        start.assert_called_once()
        self.assertIn("checking in the background", "\n".join(lines))

    def test_precedence(self):
        """--set > --from > existing > profile > detection > user_type default > schema default."""
        root = make_repo(self.d / "acme", NODE)
        P.save({"report": {"style": "detailed"}, "budget": {"pace_target_pct": 60}, "models": {"effort": "high"},
                "project": {"user_type": "lead"}})
        self.init(root, yes=True, set=W.parse_sets(["limits.heavy_slots=3"]),
                  **{"from": {"budget": {"pace_target_pct": 50}, "limits": {"heavy_slots": 2, "max_chats": 3}}})
        c = self.cfg(root)
        self.assertEqual(c["limits"]["heavy_slots"], 3)          # --set beats --from
        self.assertEqual(c["limits"]["max_chats"], 3)            # --from beats detection
        self.assertEqual(c["budget"]["pace_target_pct"], 50)     # --from beats profile
        self.assertEqual(c["report"]["style"], "detailed")       # profile beats user_type default (lead: short)
        self.assertEqual(c["commands"]["test"], "npm test")      # detection
        self.assertEqual(c["models"]["clear_ticket_model"], C.field_for("models.clear_ticket_model").default)
        C.set_key(root, "models.effort", "low")                  # existing beats profile
        self.init(root, yes=True)
        self.assertEqual(self.cfg(root)["models"]["effort"], "low")

    def test_ask_all_walks_every_setting(self):
        root = make_repo(self.d / "acme", NODE)
        self.assertEqual(self.init(root, answers=[""] * 40, interactive=True, ask_all=True), 0, self.out)
        self.assertGreater(len(self.asked), 20)
        self.assertEqual(self.cfg(root)["commands"]["gate"], "npm run lint && npm test")

    def test_member_flag_without_config_fails(self):
        root = make_repo(self.d / "acme")
        self.assertEqual(self.init(root, yes=True, set={"project": {"user_type": "member"}}), 2)
        self.assertFalse(util.config_path(root).exists())

    def test_rerun_keeps_role_edits_and_shows_diff(self):
        root = make_repo(self.d / "acme", NODE)
        self.init(root, yes=True)
        role = util.kit_dir(root) / "roles" / "developer.md"
        if role.exists():
            role.write_text("my edits")
        self.init(root, yes=True, set=W.parse_sets(["limits.max_chats=2", "roles=lead,developer,qa"]))
        self.assertIn("max_chats = 2", self.out)
        self.assertEqual(set(self.cfg(root)["roles"]), {"assistant", "developer", "qa"})
        if role.exists():
            self.assertEqual(role.read_text(), "my edits")


class AnswersTest(Base):
    def test_flat_and_shipped_answer_files(self):
        n = W.normalize_answers({"project": "acme-app", "owner": "Alex", "max_chats": 3, "report_style": "short",
                                 "quiet_hours": "21:00-08:00", "release": "make release",
                                 "roles": ["lead"], "approvals": ["push"], "gate": "make ci"})
        self.assertEqual(n["project"], {"name": "acme-app", "owner": "Alex"})
        self.assertEqual(n["limits"]["max_chats"], 3)
        self.assertEqual([k for k, v in n["approvals"].items() if v], ["push"])
        with self.assertRaises(C.ConfigError):
            W.normalize_answers({"colour": "red"})
        with self.assertRaises(C.ConfigError):
            W.parse_sets(["limits.nope=1"])
        for f in sorted((Path(W.__file__).parent / "templates" / "answers").glob("*.toml")):
            with self.subTest(f.name):
                preset = W.load_answers(str(f))
                if preset.get("project", {}).get("user_type") == "member":
                    continue
                root = make_repo(self.d / f.stem)
                self.assertEqual(self.init(root, yes=True, **{"from": preset}), 0, self.out)

    def test_cli(self):
        from agentrykit.cli import main
        plain = self.d / "plain"
        plain.mkdir()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(main(["init", "--yes", "--dir", str(plain)]), 2)
        self.assertIn("git init", err.getvalue())
        root = make_repo(self.d / "acme", NODE)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.object(D, "detect_machine", lambda: MACHINE):
            self.assertEqual(main(["init", "--yes", "--print", "--dir", str(root)]), 0)
        self.assertIn("AgentryKit for acme\n", out.getvalue())   # the folder name, not package.json's
        self.assertIn("package.json name is 'acme-app'", out.getvalue())
        self.assertFalse(util.kit_dir(root).exists())


if __name__ == "__main__":
    unittest.main()
