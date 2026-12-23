"""Board actions from the TUI: every action has a key or a palette row, and each one works from keys
and typed answers alone, driven headless through the board pane's View, loop and run_entry."""
import io
import tempfile
import unittest
from pathlib import Path

from agentrykit import board as B
from agentrykit import boardpane as P
from agentrykit import inbox as IB
from agentrykit import palette as PL


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.b = B.Board(Path(self.tmp.name))
        self.b.add("developer", "Queued one")                          # T-1
        self.b.add("developer", "Running one")                         # T-2
        self.b.claim("T-2", "shop Developer · T-2")
        self.b.add("developer", "Blocked one")                         # T-3
        self.b.update("T-3", status="blocked", note="which?", ask_owner=True)

    def tearDown(self):
        self.tmp.cleanup()

    def view(self):
        return P.View(lambda: P.ordered(self.b.all()), size=lambda: (48, 30))

    def do(self, name, tid=None, answers=()):
        out = io.StringIO()
        seq = iter(answers)
        t = self.b.get(tid) if tid else None
        msg = P.run_entry(name, t, None, self.b, out, ask=lambda _p: next(seq, ""))
        return msg, out.getvalue()


class ReachTest(Base):
    def test_every_action_has_a_key_in_the_overlay_or_a_palette_row(self):
        overlay = "\n".join(P.help_lines(80, 200))
        tickets = [None] + self.b.all() + [dict(self.b.get("T-1"), claim={"human": True}, status="in-progress")]
        in_palette = {e.name for t in tickets for e in PL.search("", t)}
        names = ["ticket.add", "ticket.note", "ticket.status", "ticket.block", "ticket.park", "ticket.requeue",
                 "ticket.take", "ticket.release", "inbox.add", "inbox.route", "ticket.answer", "ticket.review",
                 "settings.open"]
        for n in names:
            e = PL.get(n)
            self.assertIsNotNone(e, n)
            self.assertTrue(e.run, n)
            self.assertIn(f"  {PL.key_label(e.key)}  {e.title}", overlay, n)
            if n != "ticket.review":                       # no ticket here is in review
                self.assertIn(n, in_palette, n)

    def test_the_palette_lists_every_settings_section(self):
        from agentrykit import settings as S
        names = {e.name for e in PL.search("settings")}
        for sid, *_ in S.SECTIONS:
            self.assertIn(f"settings.{sid}", names)

    def test_help_bar_names_the_main_keys_when_it_fits(self):
        foot = P.frame(self.b.all(), width=80, height=24, clock="12:00")[-1]
        for word in ("n new", ": commands", "? help", "q close"):
            self.assertIn(word, foot)


class KeysTest(Base):
    def test_colon_and_ctrl_p_open_the_palette_typing_filters_and_enter_runs(self):
        for opener in (":", "\x10"):
            v = self.view()
            v.key(opener)
            self.assertEqual(v.mode, "palette")
            for ch in "note":
                v.key(ch)
            self.assertEqual(v.matches()[0].name, "ticket.note")
            self.assertIn("Add a note", "\n".join(v.lines()))
            self.assertEqual(v.key("\r"), "palette:ticket.note")
            self.assertEqual(v.mode, "list")

    def test_palette_backspace_arrows_and_esc(self):
        v = self.view()
        v.key(":")
        v.key("z"); v.key("z")
        self.assertIn("nothing matches", "\n".join(v.lines()))
        v.key("\x7f"); v.key("\x7f")
        self.assertEqual(v.query, "")
        v.key("\x1b[B")
        self.assertEqual(v.psel, 1)
        v.key("j")                                   # a letter is typed, not a move
        self.assertEqual(v.query, "j")
        v.key("\x1b")
        self.assertEqual(v.mode, "list")

    def test_palette_rows_fit_a_narrow_pane(self):
        v = P.View(lambda: P.ordered(self.b.all()), size=lambda: (32, 20))
        v.key(":")
        from agentrykit import term
        for line in v.lines():
            self.assertLessEqual(term.width(line), 32, line)

    def test_board_keys_return_their_action_only_when_it_applies(self):
        v = self.view()                              # T-3 (blocked) is selected first
        self.assertEqual(v.selected()["id"], "T-3")
        self.assertEqual(v.key("c"), "palette:ticket.note")
        self.assertEqual(v.key("n"), "palette:ticket.add")
        self.assertEqual(v.key("b"), None)           # already blocked
        self.assertEqual(v.key("R"), None)           # not taken by a person
        self.assertEqual(v.key("i"), "palette:inbox.add")
        v.key("\r")                                  # in the detail view the keys act on the shown ticket
        self.assertEqual(v.key("p"), "palette:ticket.park")
        self.assertIn(": more", v.lines()[-1])            # a narrow pane points at the palette
        v.size = lambda: (120, 30)
        self.assertIn("c note", v.lines()[-1])           # a wide one names the ticket's keys

    def test_overlay_scrolls(self):
        v = P.View(lambda: P.ordered(self.b.all()), size=lambda: (40, 10))
        v.key("?")
        first = v.lines()
        v.key("j"); v.key("j")
        self.assertNotEqual(first, v.lines())
        self.assertIn("scroll", v.lines()[-1])


class ActionsTest(Base):
    def test_add_with_role_priority_title_scope(self):
        msg, _ = self.do("ticket.add", answers=["", "P0", "Fix the login", "only the web page"])
        t = self.b.get("T-4")
        self.assertIn("T-4 added", msg)
        self.assertEqual((t["role"], t["priority"], t["title"], t["scope"]),
                         ("developer", "P0", "Fix the login", "only the web page"))

    def test_add_without_a_title_is_cancelled(self):
        msg, _ = self.do("ticket.add", answers=["", "", "", ""])
        self.assertIn("Cancelled", msg)
        self.assertEqual(len(self.b.all()), 3)

    def test_note(self):
        self.do("ticket.note", "T-1", ["looked at it"])
        self.assertEqual(self.b.get("T-1")["notes"][-1]["text"], "looked at it")

    def test_block_needs_a_note(self):
        msg, _ = self.do("ticket.block", "T-1", ["", ""])
        self.assertIn("Cancelled", msg)
        self.assertEqual(self.b.get("T-1")["status"], "new")
        self.do("ticket.block", "T-1", ["Stripe or Razorpay?"])
        t = self.b.get("T-1")
        self.assertEqual((t["status"], t["notes"][-1]["text"]), ("blocked", "Stripe or Razorpay?"))

    def test_park_needs_an_unpark_condition(self):
        self.do("ticket.park", "T-1", ["", "the 4.1 release is out"])
        t = self.b.get("T-1")
        self.assertEqual((t["status"], t["notes"][-1]["text"]), ("parked", "un-park when the 4.1 release is out"))

    def test_status_by_number_or_name_and_blocked_routes_through_block(self):
        self.do("ticket.status", "T-1", ["review", "built"])
        self.assertEqual(self.b.get("T-1")["status"], "review")
        self.do("ticket.status", "T-1", ["block", "why?"])
        self.assertEqual(self.b.get("T-1")["status"], "blocked")
        msg, _ = self.do("ticket.status", "T-1", ["nonsense"])
        self.assertIn("Not done", msg)

    def test_requeue_take_release(self):
        self.do("ticket.requeue", "T-2", ["start again"])
        t = self.b.get("T-2")
        self.assertEqual((t["status"], t["owner"]), ("triaged", ""))
        self.do("ticket.take", "T-2")
        t = self.b.get("T-2")
        self.assertEqual(t["status"], "in-progress")
        self.assertTrue(t["claim"]["human"])
        msg, _ = self.do("ticket.release", "T-1")
        self.assertIn("not taken by a person", msg)
        self.do("ticket.release", "T-2", [""])
        self.assertEqual(self.b.get("T-2")["status"], "triaged")

    def test_inbox_add_and_route_to_an_existing_and_a_new_ticket(self):
        self.do("inbox.add", answers=["dark mode on the web page"])
        self.do("inbox.add", answers=["export to CSV"])
        box = IB.Inbox(self.b)
        self.assertEqual([i["id"] for i in box.open_items()], ["I-1", "I-2"])
        self.do("inbox.route", answers=["1", "T-1"])
        self.assertEqual(box.all()[0]["to"], "T-1")
        self.assertIn("from inbox I-1", self.b.get("T-1")["notes"][-1]["text"])
        msg, _ = self.do("inbox.route", answers=["I-2", "new", "", "P2", "", ""])
        self.assertEqual(box.all()[1]["to"], "T-4")
        t = self.b.get("T-4")
        self.assertEqual((t["title"], t["from"], t["priority"]), ("export to CSV", "I-2", "P2"))
        self.assertEqual(self.do("inbox.route")[0], "The inbox is empty.")

    def test_inbox_refuses_routing_twice_and_a_missing_ticket(self):
        box = IB.Inbox(self.b)
        box.add("x")
        with self.assertRaises(B.BoardError):
            box.route("I-1", "T-99")
        box.route("I-1", "T-1")
        with self.assertRaises(IB.InboxError):
            box.route("I-1", "T-2")


class WalkTest(Base):
    def test_a_keys_only_walk_through_the_loop(self):
        """n adds, : + typed name + Enter notes, ? shows the overlay, q quits: no shell command anywhere."""
        keys = iter(["n", "", ":", *"note", "\r", "?", "\x1b", "q"])
        answers = iter(["", "", "From the pane", "", "a note from the palette"])
        out = io.StringIO()

        def on_action(act, t):
            P.run_entry(act.split(":", 1)[1], t, None, self.b, out, ask=lambda _p: next(answers, ""))
        rc = P.loop(self.view(), every=0, out=out, read_key=lambda _: next(keys), on_action=on_action)
        self.assertEqual(rc, 0)
        self.assertEqual(self.b.get("T-4")["title"], "From the pane")
        self.assertIn("a note from the palette", [n["text"] for n in self.b.get("T-3")["notes"]])
        self.assertIn("Inbox", out.getvalue())       # the overlay was drawn
