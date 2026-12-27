"""The owner's side of the terminal: `ak answer`, `ak review`, `ak stop --all`, and an
`ak status` that leads with what needs you."""
import io
import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_registry import Base  # noqa: E402

from agentrykit import answer as A  # noqa: E402
from agentrykit import board as B  # noqa: E402
from agentrykit import cockpit as C  # noqa: E402
from agentrykit import diffview as D  # noqa: E402
from agentrykit import headless as H  # noqa: E402
from agentrykit import home  # noqa: E402
from agentrykit import needs  # noqa: E402
from agentrykit import owner  # noqa: E402
from agentrykit import registry as R  # noqa: E402
from agentrykit import stop as S  # noqa: E402
from agentrykit import up as UP  # noqa: E402
from agentrykit import util  # noqa: E402

CONFIG = '[project]\nname = "%s"\n\n[roles.assistant]\n\n[roles.developer]\n'
AGENT_VARS = ("AGENTRYKIT_NAME", "AGENTRYKIT_ROLE", "AGENTRYKIT_TICKET", "CLAUDECODE", "AI_AGENT")
G = ["git", "-c", "user.email=a@example.invalid", "-c", "user.name=a"]


class TTY(io.StringIO):
    def isatty(self):
        return True


class OwnerBase(Base):
    def setUp(self):
        super().setUp()
        self.human = mock.patch.dict(os.environ, {"TMUX": ""})
        self.human.start()
        at_terminal = mock.patch.object(owner, "_tty", return_value=True)     # the owner at their own terminal
        at_terminal.start()
        self.addCleanup(at_terminal.stop)
        for k in AGENT_VARS:                       # these tests run as the human, not as a chat
            os.environ.pop(k, None)
        self.root = self.project("acme-app")
        self.b = B.Board(B.kit_state_dir(self.root))
        self.key = B.key_of(self.root)
        self.b.add("developer", "Add /health")                                 # T-1
        self.b.add("developer", "Payments: pick a provider")                   # T-2
        self.b.update("T-2", status="blocked", note="Stripe or Razorpay for India?")
        self.b.add("developer", "Dark mode")                                   # T-3
        self.b.update("T-3", status="review", note="built; 4 tests")

    def tearDown(self):
        self.human.stop()
        super().tearDown()

    def project(self, name: str) -> Path:
        root = self.repo(name)
        util.atomic_write(util.config_path(root), CONFIG % name)
        R.ensure(root)
        return root

    def at(self, root=None):
        return mock.patch.dict(os.environ, {"AGENTRYKIT_ROOT": str(root or self.root)})

    def run_ak(self, *argv, root=None):
        with self.at(root):
            return self.ak(*argv)

    def branch(self, tid: str, text: str = "print('dark')\n") -> None:
        git = lambda *a: subprocess.run([*G, "-C", str(self.root), *a], check=True, capture_output=True)
        git("checkout", "-q", "-b", f"agentrykit/{tid}")
        (self.root / "dark.py").write_text(text)
        git("add", "dark.py")
        git("commit", "-q", "-m", "dark mode")
        git("checkout", "-q", "main")


class AnswerTest(OwnerBase):
    def test_answer_puts_the_reply_on_the_ticket_and_requeues_it(self):
        rc, out, err = self.run_ak("answer", "T-2", "Razorpay")
        self.assertEqual(rc, 0, err)
        t = self.b.get("T-2")
        self.assertEqual(t["status"], "triaged")
        self.assertEqual(t["decision"]["verdict"], "reply")
        self.assertEqual(t["decision"]["text"], "Razorpay")
        self.assertIn(B.shown("T-2", self.key), out)
        self.assertIn("Razorpay", out)

    def test_answer_with_no_ticket_lists_what_needs_you_with_real_ids(self):
        rc, out, _ = self.run_ak("answer")
        self.assertEqual(rc, 0)
        self.assertIn(f'{B.shown("T-2", self.key)} asks "Stripe or Razorpay for India?"', out)
        self.assertIn(f'ak answer {B.shown("T-2", self.key)} "', out)
        self.assertNotIn("T-n", out)

    def test_nothing_waiting_says_so(self):
        self.run_ak("answer", "T-2", "Razorpay")
        rc, out, _ = self.run_ak("answer")
        self.assertEqual(rc, 0)
        self.assertIn("Nothing needs you", out)

    def test_answer_without_text_and_without_a_terminal_explains(self):
        rc, _, err = self.run_ak("answer", "T-2")
        self.assertEqual(rc, 2)
        self.assertIn(f'ak answer {B.shown("T-2", self.key)} "', err)

    def test_answer_prompts_on_a_terminal_and_shows_the_question(self):
        out = io.StringIO()
        rc = A.answer(self.root, "T-2", "", out=out, ask=lambda prompt: "Razorpay", tty=True)
        self.assertEqual(rc, 0)
        self.assertIn("Stripe or Razorpay for India?", out.getvalue())
        self.assertEqual(self.b.get("T-2")["decision"]["text"], "Razorpay")

    def test_an_empty_typed_answer_changes_nothing(self):
        rc = A.answer(self.root, "T-2", "", out=io.StringIO(), ask=lambda prompt: "  ", tty=True)
        self.assertEqual(rc, 1)
        self.assertEqual(self.b.get("T-2")["status"], "blocked")

    def test_a_ticket_that_is_not_waiting_is_refused_plainly(self):
        rc, _, err = self.run_ak("answer", "T-1", "hello")
        self.assertEqual(rc, 2)
        self.assertIn(B.shown("T-1", self.key), err)
        self.assertNotIn("Traceback", err)

    def test_a_chat_cannot_answer_for_the_owner(self):
        for var in ("AGENTRYKIT_ROLE", "CLAUDECODE"):
            with mock.patch.dict(os.environ, {var: "1"}):
                rc, _, err = self.run_ak("answer", "T-2", "Stripe")
                self.assertEqual(rc, 2, var)
                self.assertIn("owner", err)
            self.assertEqual(self.b.get("T-2")["status"], "blocked", var)
            self.assertNotIn("decision", self.b.get("T-2"))

    def test_attach_on_a_blocked_ticket_with_no_chat_points_at_ak_answer(self):
        from agentrykit import attach
        cfg = B.kit_config(self.root)
        with mock.patch("agentrykit.attach.find_worker", return_value=None):
            rc, out, _ = self.run_ak("attach", "T-2")
        self.assertIn('ak answer T-2 "', out)
        self.assertNotIn("board requeue", out)
        del attach, cfg, rc


class ReviewTest(OwnerBase):
    def test_review_with_no_ticket_lists_review_tickets(self):
        rc, out, _ = self.run_ak("review")
        self.assertEqual(rc, 0)
        self.assertIn(B.shown("T-3", self.key), out)
        self.assertIn("Dark mode", out)
        self.assertIn(f"ak review {B.shown('T-3', self.key)}", out)
        self.assertNotIn("T-2", out)

    def test_review_shows_the_branch_diff(self):
        self.branch("T-3")
        rc, out, _ = self.run_ak("review", "T-3", "--no-pager")
        self.assertEqual(rc, 0)
        self.assertIn("dark.py", out)
        self.assertIn("+print('dark')", out)
        self.assertNotIn("\x1b[", out)             # not a terminal: no colour codes
        self.assertIn(f"ak review {B.shown('T-3', self.key)} --approve", out)

    def test_review_without_a_branch_says_there_is_no_diff(self):
        rc, out, _ = self.run_ak("review", "T-3", "--no-pager")
        self.assertEqual(rc, 0)
        self.assertIn("no diff", out.lower())

    def test_approve_records_the_owners_decision(self):
        rc, out, err = self.run_ak("review", "T-3", "--approve")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.b.get("T-3")["decision"]["verdict"], "approve")
        self.assertIn("approved", out)

    def test_reject_needs_a_reason_and_records_it(self):
        rc, _, err = self.run_ak("review", "T-3", "--reject", "")
        self.assertEqual(rc, 2)
        rc, _, err = self.run_ak("review", "T-3", "--reject", "no tests for the toggle")
        self.assertEqual(rc, 0, err)
        d = self.b.get("T-3")["decision"]
        self.assertEqual((d["verdict"], d["text"]), ("reject", "no tests for the toggle"))

    def test_strict_worker_uid_is_refused_before_the_ticket_lookup(self):
        """A strict-mode worker cannot read the owner's board; the refusal names the uid, not 'no ticket'."""
        from agentrykit import strict
        with mock.patch.object(strict, "is_owner", return_value=False):
            for argv in (("answer", "T-99", "yes"), ("review", "T-99", "--approve"), ("review", "T-3", "--approve")):
                rc, _, err = self.run_ak(*argv)
                self.assertEqual(rc, 2, argv)
                self.assertIn("runs as uid", err, argv)
                self.assertIn("not the owner", err, argv)
                self.assertNotIn("no ticket", err, argv)
        self.assertNotIn("decision", self.b.get("T-3"))

    def test_a_chat_cannot_approve(self):
        with mock.patch.dict(os.environ, {"AGENTRYKIT_ROLE": "developer"}):
            rc, _, err = self.run_ak("review", "T-3", "--approve")
        self.assertEqual(rc, 2)
        self.assertNotIn("decision", self.b.get("T-3"))

    def test_interactive_review_needs_a_word_and_enter_not_one_key(self):
        said = []
        for typed, verdict in (("a", None), ("", None), ("approve", "approve")):
            out = io.StringIO()
            A.review(self.root, "T-3", out=out, ask=lambda prompt, typed=typed: said.append(prompt) or typed,
                     tty=True, pager=False)
            got = (self.b.get("T-3").get("decision") or {}).get("verdict")
            self.assertEqual(got, verdict, repr(typed))
        self.assertIn("approve", said[0])

    def test_interactive_reject_asks_why(self):
        answers = iter(["reject", "toggle is not keyboard reachable"])
        A.review(self.root, "T-3", out=io.StringIO(), ask=lambda prompt: next(answers), tty=True, pager=False)
        d = self.b.get("T-3")["decision"]
        self.assertEqual((d["verdict"], d["text"]), ("reject", "toggle is not keyboard reachable"))


class DiffViewTest(OwnerBase):
    def test_colour_only_on_a_terminal(self):
        self.branch("T-3")
        plain = D.text(self.root, "main", "agentrykit/T-3", colour=False)
        self.assertNotIn("\x1b[", plain)
        self.assertIn("\x1b[", D.text(self.root, "main", "agentrykit/T-3", colour=True))
        self.assertIn("1 file changed", plain)

    def test_a_long_diff_goes_through_the_pager_on_a_terminal(self):
        seen = []
        out = TTY()
        D.show("x\n" * 200, out, height=24, run=lambda argv, text: seen.append(argv) or 0,
               env={"PAGER": "less"})
        self.assertEqual(seen[0][0], "less")
        self.assertIn("-R", seen[0])
        self.assertEqual(out.getvalue(), "")

    def test_a_short_diff_or_a_pipe_or_no_pager_prints_straight(self):
        boom = lambda argv, text: self.fail("pager used")
        out = TTY()
        D.show("x\n" * 5, out, height=24, run=boom, env={})
        self.assertEqual(out.getvalue().count("x"), 5)
        out = io.StringIO()
        D.show("x\n" * 200, out, height=24, run=boom, env={})
        self.assertEqual(out.getvalue().count("x"), 200)
        out = TTY()
        D.show("x\n" * 200, out, height=24, run=boom, env={}, pager=False)
        self.assertEqual(out.getvalue().count("x"), 200)

    def test_main_branch_cannot_be_an_option(self):              # main_branch injection
        self.branch("T-3")
        (self.root.parent / "x...agentrykit").mkdir()
        with self.assertRaises(RuntimeError):
            D.text(self.root, f"--output={self.root.parent}/x", "agentrykit/T-3")
        self.assertFalse((self.root.parent / "x...agentrykit" / "T-3").exists())

    def test_ak_do_uses_the_same_coloured_paged_diff(self):
        from agentrykit import do
        self.branch("T-3")
        with mock.patch.object(D, "show") as show:
            do.show_diff(self.root, "main")
        self.assertTrue(show.called)


class StopTest(OwnerBase):
    def setUp(self):
        super().setUp()
        self.other = self.project("docs-site")
        bin_dir = self.d / "bin"
        bin_dir.mkdir()
        tmux = bin_dir / "tmux"
        tmux.write_text(f"#!/bin/sh\nexec {sys.executable} {Path(__file__).resolve().parent / 'fake_tmux.py'} \"$@\"\n")
        tmux.chmod(tmux.stat().st_mode | stat.S_IEXEC)
        self.p_env = mock.patch.dict(os.environ, {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                                                  "FAKE_TMUX_STATE": str(self.d / "tmux.json")})
        self.p_env.start()
        self.p_watch = mock.patch("agentrykit.watcher.stop", side_effect=lambda root: "watcher not running")
        self.p_watch.start()
        self.p_home = mock.patch.object(home, "down", return_value=["Home is not running"])
        self.home_down = self.p_home.start()

    def tearDown(self):
        self.p_home.stop()
        self.p_watch.stop()
        self.p_env.stop()
        super().tearDown()

    def paused(self, root) -> bool:
        return next(p.paused for p in R.load() if p.root == root)

    def test_stop_pauses_this_project_closes_its_cockpit_and_ends_its_workers(self):
        cfg = B.kit_config(self.root)
        C.up(self.root, cfg)
        self.assertTrue(C.L.has_session(cfg))
        killed = []
        state = B.kit_state_dir(self.root)
        H.write_record(state, {"ticket": "T-1", "pid": 424242, "role": "developer"})
        with mock.patch.object(H, "alive", return_value=True), \
                mock.patch.object(S.os, "kill", side_effect=lambda pid, sig: killed.append(pid)):
            rc, out, err = self.run_ak("stop")
        self.assertEqual(rc, 0, err)
        self.assertTrue(self.paused(self.root))
        self.assertFalse(self.paused(self.other))
        self.assertFalse(C.L.has_session(cfg))
        self.assertEqual(killed, [424242])
        self.assertIn("ak resume", out)
        self.assertFalse(self.home_down.called)

    def test_stop_all_stops_every_project_and_home(self):
        rc, out, err = self.run_ak("stop", "--all")
        self.assertEqual(rc, 0, err)
        self.assertTrue(self.paused(self.root) and self.paused(self.other))
        self.assertTrue(self.home_down.called)
        self.assertIn("acme-app", out)
        self.assertIn("docs-site", out)
        self.assertIn("ak resume --all", out)

    def test_stop_all_works_outside_any_project(self):
        with mock.patch.dict(os.environ, {"AGENTRYKIT_ROOT": ""}), mock.patch.object(
                B, "project_root", side_effect=B.BoardError("not in a project")):
            rc, _, err = self.ak("stop", "--all")
        self.assertEqual(rc, 0, err)
        self.assertTrue(self.paused(self.other))

    def test_resume_undoes_the_pause(self):
        self.run_ak("stop", "--all")
        rc, out, _ = self.run_ak("resume")
        self.assertEqual(rc, 0)
        self.assertFalse(self.paused(self.root))
        self.assertTrue(self.paused(self.other))
        self.run_ak("resume", "--all")
        self.assertFalse(self.paused(self.other))

    def test_paused_shows_in_status_and_on_the_board_pane(self):
        self.run_ak("stop")
        text = C.status(self.root, B.kit_config(self.root))
        self.assertIn("PAUSED", "\n".join(text.splitlines()[1:3]))
        self.assertIn("ak resume", text)
        self.assertTrue(S.is_paused(self.root))
        self.assertFalse(S.is_paused(self.other))

    def test_the_board_pane_comes_back_when_it_was_closed(self):
        import json
        cfg = B.kit_config(self.root)
        C.up(self.root, cfg)
        st = json.loads((self.d / "tmux.json").read_text())
        win = next(iter(st["sessions"].values()))["windows"][0]
        self.assertEqual(len(win["panes"]), 3)          # the chat, the board, the pane under it
        self.assertEqual(C.up(self.root, cfg), [], "nothing to do while all three panes are there")
        win["panes"].pop()                         # the task box closed
        (self.d / "tmux.json").write_text(json.dumps(st))
        self.assertEqual(C.up(self.root, cfg), ["the pane under the board is back"])
        st = json.loads((self.d / "tmux.json").read_text())
        win = next(iter(st["sessions"].values()))["windows"][0]
        win["panes"][1:] = []                      # the owner pressed q (or Ctrl-C) on the board pane: both go
        (self.d / "tmux.json").write_text(json.dumps(st))
        did = C.up(self.root, cfg)
        self.assertTrue(any("board" in line for line in did), did)
        st = json.loads((self.d / "tmux.json").read_text())
        self.assertEqual(len(next(iter(st["sessions"].values()))["windows"][0]["panes"]), 3)

    def test_only_the_board_closed_brings_back_one_pane_under_it_not_two(self):
        import json
        cfg = B.kit_config(self.root)
        C.up(self.root, cfg)
        st = json.loads((self.d / "tmux.json").read_text())
        win = next(iter(st["sessions"].values()))["windows"][0]
        win["panes"].pop(1)                        # the board closed; the pane under it stayed open
        (self.d / "tmux.json").write_text(json.dumps(st))
        C.up(self.root, cfg)
        st = json.loads((self.d / "tmux.json").read_text())
        cmds = [p["cmd"] for p in next(iter(st["sessions"].values()))["windows"][0]["panes"]]
        self.assertEqual(sum("home panel usage" in c for c in cmds), 1, cmds)
        self.assertEqual(sum("board list" in c for c in cmds), 1, cmds)


class StatusTest(OwnerBase):
    def status(self) -> str:
        with mock.patch.object(C.L, "running_workers", return_value=[]), \
                mock.patch.object(C.L, "has_session", return_value=False):
            return C.status(self.root, B.kit_config(self.root))

    def test_status_leads_with_what_needs_you(self):
        lines = self.status().splitlines()
        self.assertTrue(lines[1].startswith(f'1 needs you: {B.shown("T-2", self.key)} asks "Stripe or Razorpay for India?"'), lines[:3])

    def test_status_names_real_tickets_in_its_hints(self):
        text = self.status()
        self.assertIn(f'ak answer {B.shown("T-2", self.key)} "<your answer>"', text)
        self.assertNotIn("T-n", text)
        self.assertNotIn("board requeue", text)

    def test_status_lists_review_tickets_with_the_command(self):
        text = self.status()
        self.assertIn("review (finished, waiting to be checked):", text)
        self.assertIn(f"ak review {B.shown('T-3', self.key)}", text)
        self.assertIn("Dark mode", text)

    def test_status_makes_few_git_calls(self):
        real, calls = subprocess.run, []

        def spy(argv, *a, **kw):
            if isinstance(argv, (list, tuple)) and argv and argv[0] == "git":
                calls.append(list(argv))
            return real(argv, *a, **kw)
        with mock.patch.object(subprocess, "run", spy):
            self.status()
        self.assertLessEqual(len(calls), 2, calls)

    def test_status_times_are_local_never_utc(self):
        from agentrykit import watcher
        line = "watcher running (pid 7); last tick 2026-11-12T03:04:05Z; last message never; 0 waiting"
        with self.at(), mock.patch.object(watcher, "status_text", return_value=line), \
                mock.patch.object(C.L, "running_workers", return_value=[]):
            text = UP.status()
        self.assertNotRegex(text, r"\d\dT\d\d:\d\d:\d\dZ")
        self.assertRegex(text.splitlines()[-1], r"last tick (\d+ \w+ )?\d\d:\d\d;")
        self.assertRegex(text.splitlines()[0], r": (\d+ \w+ )?\d\d:\d\d$")

    def test_one_needs_you_line_across_projects(self):
        other = self.project("docs-site")
        ob = B.Board(B.kit_state_dir(other))
        ob.add("developer", "Rewrite the intro")
        ob.update("T-1", status="blocked", note="Formal or friendly?")
        first = needs.machine()
        self.assertTrue(first.startswith("2 need you: "), first)
        self.assertIn(f"{B.shown('T-2', B.key_of(self.root))} asks", first)
        self.assertIn(f"{B.shown('T-1', B.key_of(other))} asks", first)
        self.assertFalse(re.search(r"\x1b", first))


if __name__ == "__main__":
    import unittest
    unittest.main()


class SignedTest(OwnerBase):
    """Terminal answers are signed with the owner's key, and a chat cannot write one."""

    def test_a_terminal_answer_is_signed_as_the_owners(self):
        from agentrykit import web
        self.assertEqual(self.run_ak("review", "T-3", "--approve")[0], 0)
        t = self.b.get("T-3")
        self.assertEqual(t["decision"]["by"], "owner (terminal)")
        self.assertTrue(web.decision_ok(t))
        self.assertEqual(self.run_ak("answer", "T-2", "Razorpay")[0], 0)   # blocked without --ask-owner
        self.assertTrue(web.decision_ok(self.b.get("T-2")))

    def test_a_chat_cannot_use_the_terminal_name_directly(self):
        from agentrykit import web
        self.b.update("T-3", ask_owner=True, by="acme-app Developer · T-3")
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
            with self.assertRaises(web.WebError):
                web.decide(R.ensure(self.root)[0].key, "T-3", "approve", by="owner (terminal)")
        self.assertNotIn("decision", self.b.get("T-3"))
        with self.assertRaises(web.WebError):
            web.decide(R.ensure(self.root)[0].key, "T-3", "approve", by="owner (elsewhere)")

    def test_a_forged_decision_does_not_clear_the_needs_you_line(self):
        t = self.b.get("T-3")
        t["needs_owner"] = True
        t["decision"] = {"verdict": "approve", "text": "", "by": "owner (terminal)", "at": B.now(), "sig": "0" * 64}
        self.b._write(t)
        self.assertTrue(needs.waiting(self.b.get("T-3")))
        rc, out, _ = self.run_ak("status")
        self.assertIn(f"{B.shown('T-3', self.key)} to review", out)
        self.assertEqual(self.run_ak("review", "T-3", "--approve")[0], 0)   # the real owner still can
        self.assertFalse(needs.waiting(self.b.get("T-3")))


class TopChat47DecisionTest(OwnerBase):
    """The top chat's own approval in 47 mode is recorded under its own name, never as the owner, and is
    not echoed back to it; an owner's answer about a ticket already done is not delivered."""

    def box(self):
        from agentrykit import projects as PJ
        return PJ.home_dir() / "outbox" / R.ensure(self.root)[0].key / "assistant"

    def deliver(self):
        from agentrykit import home_tick as HT
        sent = []
        with mock.patch("agentrykit.watcher.type_message", side_effect=lambda p, t, **k: sent.append(t) or ""):
            HT._deliver_outbox(R.ensure(self.root)[0].key, "assistant", "%1", self.root)
        return sent

    def as_chat(self, role):
        top = role if role in owner.TOP_ROLES else None
        return mock.patch.multiple(owner, chat_role=mock.Mock(return_value=role), in_47=mock.Mock(return_value=True),
                                   top_chat_role=mock.Mock(return_value=top), ancestor_role=mock.Mock(return_value=role))

    def test_a_47_approval_is_the_top_chats_own_and_not_echoed_back(self):
        from agentrykit import web
        with self.as_chat("assistant"), mock.patch.dict(os.environ, {"AGENTRYKIT_NAME": "acme-app's Assistant"}):
            A.decide(self.root, "T-3", "approve")
        t = self.b.get("T-3")
        self.assertEqual(t["decision"]["by"], "acme-app's Assistant (47 mode)")
        self.assertTrue(web.decision_ok(t))                       # it still lets the merge through
        last = [n for n in t["notes"] if n["text"].endswith("approve")][-1]
        self.assertEqual((last["by"], last["text"]), ("acme-app's Assistant (47 mode)", "[47 mode] approve"))
        self.assertFalse(any("owner" in n["by"] for n in t["notes"]))
        self.assertFalse(self.box().exists())                     # nothing for the chat that made it
        hist = (web.owner_dir() / "history.jsonl").read_text()
        self.assertIn('"by": "acme-app\'s Assistant (47 mode)"', hist)

    def test_a_worker_cannot_write_a_47_decision(self):
        from agentrykit import web
        self.b.update("T-3", ask_owner=True, by="acme-app Developer · T-3")
        with self.as_chat("developer"), self.assertRaises(web.WebError):
            web.decide(R.ensure(self.root)[0].key, "T-3", "approve", by="acme-app Developer · T-3 (47 mode)")
        with self.assertRaises(web.WebError):                     # nor anyone outside a chat
            web.decide(R.ensure(self.root)[0].key, "T-3", "approve", by="x (47 mode)")
        self.assertNotIn("decision", self.b.get("T-3"))

    def test_the_owners_terminal_answer_is_labelled_terminal(self):
        self.assertEqual(self.run_ak("review", "T-3", "--approve")[0], 0)
        self.assertEqual([s.split("]")[0] for s in self.deliver()], ["[owner (terminal)"])

    def test_no_merge_it_notice_for_a_ticket_already_done(self):
        self.assertEqual(self.run_ak("review", "T-3", "--approve")[0], 0)
        self.assertIn("Next: merge it", self.box().read_text())
        self.b.update("T-3", status="done", note="merged")
        self.assertEqual(self.deliver(), [])
        self.assertFalse(self.box().exists())
