"""`ak doctor --fix` and honest health: a dead watcher, tickets with no chat, a looping
ticket, a logged-out login and leftover worktrees are each named, fail where work is stuck, and are
fixed on confirm."""
import contextlib
import io
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_after_reboot import Base  # noqa: E402
from agentrykit import board as B  # noqa: E402
from agentrykit.launch import SEP  # noqa: E402

from agentrykit import doctor as D  # noqa: E402
from agentrykit import launch as L  # noqa: E402
from agentrykit import login as LG  # noqa: E402
from agentrykit import util  # noqa: E402
from agentrykit import watcher as Wt  # noqa: E402
from agentrykit.cli import main  # noqa: E402

WHO = ("-c", "user.email=a@example.invalid", "-c", "user.name=a")


class FixBase(Base):
    def setUp(self):
        super().setUp()
        self.board.update(self.tid, status="done")          # the Base ticket is not this file's subject
        self.live = set()
        self.cockpit = False
        self.watcher_pid = None
        self.started = []
        for target, attr, fn in (
                (L, "live_panes", lambda cfg: self.live), (L, "has_session", lambda cfg: self.cockpit),
                (Wt, "running_pid", lambda root: self.watcher_pid),
                (Wt, "start", lambda root, *a, **k: self.started.append(root) or "watcher started (pid 4242)"),
                (LG, "status", lambda d="", **k: self.logins.get(d, ("in", "signed in")))):
            p = mock.patch.object(target, attr, side_effect=fn)
            p.start()
            self.addCleanup(p.stop)
        self.logins = {}

    def doctor(self, *argv, answers=()):
        out = io.StringIO()
        it = iter(answers)
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out), \
                mock.patch.object(D.Doctor, "check_tools", lambda self: None), \
                mock.patch("builtins.input", side_effect=lambda prompt="": next(it)), \
                mock.patch.object(D, "_interactive", return_value=bool(answers)):
            rc = main(["doctor", "--dir", str(self.root), *argv])
        return rc, out.getvalue()

    def checks(self):
        rc, text = self.doctor("--json")
        return rc, {c["name"]: c for c in json.loads(text)["checks"]}


class HonestHealthTest(FixBase):
    def test_a_healthy_project_is_ready(self):
        rc, text = self.doctor()
        self.assertEqual(rc, 0, text)
        self.assertIn("ready", text)

    def test_a_dead_watcher_under_a_running_cockpit_fails(self):
        self.cockpit = True
        rc, checks = self.checks()
        self.assertEqual(rc, 1)
        self.assertEqual(checks["watcher"]["status"], "fail")

    def test_a_logged_out_login_fails_and_says_how_to_sign_in(self):
        self.logins[str(self.acct)] = ("out", "not signed in")
        rc, checks = self.checks()
        self.assertEqual(rc, 1)
        self.assertEqual(checks["login"]["status"], "fail")
        self.assertIn("claude", checks["login"]["fix"])
        self.assertIn("/login", checks["login"]["fix"])

    def test_a_login_that_cannot_be_checked_is_only_a_warning(self):
        self.logins[str(self.acct)] = ("unknown", "claude auth status did not answer")
        rc, checks = self.checks()
        self.assertEqual(rc, 0)
        self.assertEqual(checks["login"]["status"], "warn")

    def test_a_looping_ticket_is_named(self):
        tid = self.board.add("developer", "flaky")["id"]
        for _ in range(2):
            self.board.claim(tid, "dev", pane="%1")
            self.board.requeue(tid, "its chat (dev) is gone; requeued by dispatch", by="dispatch")
        rc, checks = self.checks()
        self.assertEqual(checks["looping"]["status"], "warn")
        self.assertIn(tid, checks["looping"]["detail"])
        self.assertTrue(checks["looping"]["fixable"])

    def test_a_leftover_worktree_is_named(self):
        wt = Path(self.tmp.name) / "acme-app-wt" / "T-9"
        util.run(["git", "-C", str(self.root), "worktree", "add", "-q", "-b", "agentrykit/T-9", str(wt)], check=True)
        os.utime(wt, (1, 1))
        with mock.patch("agentrykit.worktree._last_activity", return_value=0.0):
            rc, checks = self.checks()
        self.assertEqual(checks["worktrees"]["status"], "warn")
        self.assertIn("1 ", checks["worktrees"]["detail"])
        self.assertIn("ak wt prune", checks["worktrees"]["fix"])


class TmuxMissingTest(FixBase):
    def test_no_ok_for_a_socket_when_tmux_is_missing(self):
        real = util.run

        def run(cmd, *a, **k):
            if isinstance(cmd, list) and cmd[:1] == ["tmux"]:
                return mock.Mock(returncode=127, stdout="", stderr="not found")
            if isinstance(cmd, list) and cmd[:1] == ["claude"]:
                return mock.Mock(returncode=0, stdout="1.0 " + " ".join(D.CLAUDE_FLAGS), stderr="")
            return real(cmd, *a, **k)
        d = D.Doctor(self.root, self.cfg)
        with mock.patch.object(util, "run", side_effect=run), mock.patch.object(util, "which", return_value="/x/claude"), \
                mock.patch("agentrykit.selfupdate.describe", return_value="v0"):
            d.check_tools()
        names = [c.name for c in d.checks]
        self.assertIn("tmux", names)
        self.assertNotIn("tmux socket", names)


class FixTest(FixBase):
    def test_fix_yes_starts_the_dead_watcher_and_ends_ready(self):
        self.cockpit = True
        Wt.start.side_effect = lambda root, *a, **k: (self.started.append(root), setattr(self, "watcher_pid", 4242),
                                                      "watcher started (pid 4242)")[2]
        rc, text = self.doctor("--fix", "--yes")
        self.assertEqual(self.started, [self.root])
        self.assertEqual(rc, 0, text)
        self.assertIn("fixed", text)
        self.assertTrue(text.rstrip().splitlines()[-1].startswith("ready"), text)

    def test_fix_asks_first_and_no_changes_nothing(self):
        self.cockpit = True
        rc, text = self.doctor("--fix", answers=["n"])
        self.assertEqual(self.started, [])
        self.assertEqual(rc, 1, text)

    def test_fix_without_a_terminal_or_yes_changes_nothing_and_says_so(self):
        self.cockpit = True
        rc, text = self.doctor("--fix")
        self.assertEqual(self.started, [])
        self.assertIn("--yes", text)
        self.assertEqual(rc, 1)

    def test_fix_puts_tickets_with_no_chat_back_in_the_queue(self):
        tid = self.board.add("developer", "left over")["id"]
        self.board.claim(tid, "dev", pane="%7")
        rc, text = self.doctor("--fix", "--yes")
        self.assertEqual(self.board.get(tid)["status"], "triaged", text)
        self.assertEqual(rc, 0, text)

    def test_fix_stops_a_looping_ticket(self):
        tid = self.board.add("developer", "flaky")["id"]
        for _ in range(2):
            self.board.claim(tid, "dev", pane="%1")
            self.board.requeue(tid, "its chat (dev) is gone; requeued by dispatch", by="dispatch")
        rc, text = self.doctor("--fix", "--yes")
        t = self.board.get(tid)
        self.assertEqual(t["status"], "blocked", text)
        self.assertIn("ak board requeue", t["notes"][-1]["text"])

    def test_fix_removes_leftover_worktrees(self):
        wt = Path(self.tmp.name) / "acme-app-wt" / "T-9"
        util.run(["git", "-C", str(self.root), "worktree", "add", "-q", "-b", "agentrykit/T-9", str(wt)], check=True)
        with mock.patch("agentrykit.worktree._last_activity", return_value=0.0), \
                mock.patch("agentrykit.worktree._cwds_in_use", return_value=set()):
            rc, text = self.doctor("--fix", "--yes")
        self.assertFalse(wt.exists(), text)

    def test_a_fix_that_fails_is_reported_not_raised(self):
        self.cockpit = True
        Wt.start.side_effect = OSError("no space left")
        rc, text = self.doctor("--fix", "--yes")
        self.assertEqual(rc, 1)
        self.assertIn("no space left", text)

    def test_json_lists_which_checks_can_be_fixed(self):
        self.cockpit = True
        rc, checks = self.checks()
        self.assertTrue(checks["watcher"]["fixable"])


class CockpitSessionTest(Base):
    """Doctor asked for the cockpit by its old name, so a live cockpit read as down and `--fix --yes`
    put the live tickets back in the queue. Here tmux is faked and knows only the real, keyed session name."""

    def setUp(self):
        super().setUp()
        self.session = L.session_name(B.kit_config(self.root))
        self.assertNotEqual(self.session, "agentrykit-acme-app", "the keyed name differs from the old one")
        self.rows = [{"pane": "%7", "pid": "1", "window": "dev", "ticket": self.tid, "role": "developer",
                      "account": "", "name": "dev-1"}]
        self.legacy_asked = []

        def has(name):
            self.legacy_asked.append(name)
            return name == self.session
        for target, attr, val in ((L, "_has", has), (L.shutil, "which", lambda x: "/usr/bin/tmux"),
                                  (L, "tmux", lambda *a, **k: "\n".join(SEP.join(r.values()) for r in self.rows)),
                                  (L, "_headless_running", lambda: []), (Wt, "running_pid", lambda root: None)):
            p = mock.patch.object(target, attr, val)
            p.start()
            self.addCleanup(p.stop)

    def doctor(self):
        d = D.Doctor(self.root, self.cfg)
        d.check_tools = lambda: None
        d.run()
        return d, {c.name: c for c in d.checks}

    def test_a_running_cockpit_is_seen_and_a_dead_watcher_fails(self):
        _, checks = self.doctor()
        self.assertEqual(checks["watcher"].status, "fail", checks["watcher"].detail)

    def test_a_ticket_with_a_live_chat_is_not_stuck(self):
        _, checks = self.doctor()
        self.assertNotIn("stuck tickets", checks)

    def test_fix_never_requeues_a_ticket_whose_chat_is_alive(self):
        """Second layer: the fixer asks again when it runs, not only when the check ran."""
        self.rows = []                                  # the chat is gone when the check runs ...
        d, checks = self.doctor()
        self.assertEqual(checks["stuck tickets"].status, "fail")
        self.rows = [{"pane": "%7", "pid": "1", "window": "dev", "ticket": self.tid, "role": "developer",
                      "account": "", "name": "dev-1"}]   # ... and back (a slow start) before --fix acts
        (fix,) = [f for i, f in d.fixers.items() if d.checks[i].name == "stuck tickets"]
        fix()
        t = self.board.get(self.tid)
        self.assertEqual(t["status"], "in-progress", t["notes"])
        self.assertEqual(t["claim"]["pane"], "%7")


class ShowTest(unittest.TestCase):
    """33 plain lines, mostly "ok", FAIL not highlighted. Failures and warnings come
    first, the ok rows fold into one count line (-v lists them), and FAIL/warn are coloured on a terminal."""

    def show(self, *argv, colour=False, env=None):
        d = mock.Mock(checks=[D.Check("ok", "python", "3.12"), D.Check("warn", "budget", "high"),
                              D.Check("ok", "git", "2.43"), D.Check("fail", "watcher", "dead", "ak up")])
        a = mock.Mock(quiet="-q" in argv, verbose="-v" in argv)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.object(D.term, "colour_on", return_value=colour):
            D._show(d, a)
        return out.getvalue()

    def test_failures_first_and_the_ok_rows_fold_into_one_line(self):
        lines = self.show().splitlines()
        self.assertTrue(lines[0].startswith("FAIL  watcher"), lines)
        self.assertTrue(lines[2].startswith("warn  budget"), lines)
        self.assertNotIn("python", "\n".join(lines))
        self.assertIn("2 checks passed", lines[-1])

    def test_verbose_lists_every_row_in_order(self):
        text = self.show("-v")
        self.assertEqual([ln.split()[1] for ln in text.splitlines() if not ln.startswith(" ")],
                         ["python", "budget", "git", "watcher"])

    def test_fail_and_warn_are_coloured_only_on_a_terminal(self):
        self.assertIn("\x1b[1;31mFAIL", self.show(colour=True))
        self.assertIn("\x1b[33mwarn", self.show(colour=True))
        self.assertNotIn("\x1b[", self.show(colour=False))


class LoginStatusTest(unittest.TestCase):
    def run_with(self, rc, stdout):
        calls = []

        def run(cmd, **k):
            calls.append((cmd, k))
            return mock.Mock(returncode=rc, stdout=stdout, stderr="")
        return calls, run

    def test_signed_in(self):
        calls, run = self.run_with(0, '{"loggedIn": true, "email": "sam@example.invalid"}')
        self.assertEqual(LG.status("", run=run)[0], "in")
        self.assertEqual(calls[0][0], ["claude", "auth", "status", "--json"])

    def test_signed_out(self):
        _, run = self.run_with(1, '{"loggedIn": false}')
        self.assertEqual(LG.status("", run=run)[0], "out")

    def test_an_old_claude_without_the_command_is_unknown(self):
        _, run = self.run_with(1, "error: unknown command 'auth'")
        self.assertEqual(LG.status("", run=run)[0], "unknown")

    def test_the_account_dir_is_passed_and_no_email_is_shown(self):
        calls, run = self.run_with(0, '{"loggedIn": true, "email": "sam@example.invalid"}')
        state, detail = LG.status("/x/claude-b", run=run)
        self.assertEqual(calls[0][1]["env"]["CLAUDE_CONFIG_DIR"], "/x/claude-b")
        self.assertNotIn("sam@", detail)


if __name__ == "__main__":
    unittest.main()
