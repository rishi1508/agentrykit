"""The cockpit's board pane: narrow layout, truncation, no wrap, no full clear."""
import datetime as dt
import io
import os
import re
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path

from agentrykit import board as B
from agentrykit import boardpane as P
from agentrykit import needs as N
from agentrykit import term as T

NOW = dt.datetime(2026, 11, 12, 12, 0, tzinfo=dt.timezone.utc)
LONG = "Exploratory test of the new checkout on mobile, tablet and the desktop site, with every payment method"


def ago(**kw) -> str:
    return (NOW - dt.timedelta(**kw)).isoformat(timespec="seconds")


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.b = B.Board(Path(self.tmp.name))
        self.b.add("developer", LONG)                                           # T-1 queued
        self.b.add("developer", "Add /health")                                  # T-2 in progress
        self.b.claim("T-2", "shop Developer · T-2")
        self.b.add("developer", "Payments: pick a provider")                    # T-3 blocked
        self.b.update("T-3", status="blocked", note="Stripe or Razorpay for India?")
        self.b.add("developer", "Dark mode")                                    # T-4 review, asks the owner
        self.b.update("T-4", status="review", ask_owner=True, note="ready: branch ak/T-4")
        self.b.add("developer", "Old thing")                                    # T-5 parked
        self.b.update("T-5", status="parked")
        self.ts = self.b.all()

    def tearDown(self):
        self.tmp.cleanup()


class TermTest(unittest.TestCase):
    def test_clip_never_exceeds_the_width_and_marks_the_cut(self):
        self.assertEqual(T.clip("abcdef", 4), "abc…")
        self.assertEqual(T.clip("abc", 4), "abc")
        self.assertEqual(T.clip("abc", 0), "")
        for n in range(1, 30):
            self.assertLessEqual(T.width(T.clip("日本語のタイトル and more text", n)), n)

    def test_clean_drops_escapes_newlines_and_control_bytes(self):
        self.assertEqual(T.clean("a\x1b[31mred\x1b[0m\nb\tc\x07"), "ared b c")

    def test_age_is_short(self):
        self.assertEqual(T.age(ago(seconds=20), NOW), "now")
        self.assertEqual(T.age(ago(minutes=5), NOW), "5m")
        self.assertEqual(T.age(ago(hours=3), NOW), "3h")
        self.assertEqual(T.age(ago(days=2), NOW), "2d")
        self.assertEqual(T.age(ago(days=21), NOW), "3w")
        self.assertEqual(T.age("", NOW), "")

    def test_colour_is_off_for_pipes_and_no_color(self):
        self.assertFalse(T.colour_on(io.StringIO(), {}))

        class Tty(io.StringIO):
            def isatty(self):
                return True
        self.assertTrue(T.colour_on(Tty(), {"TERM": "xterm"}))
        self.assertFalse(T.colour_on(Tty(), {"TERM": "xterm", "NO_COLOR": "1"}))
        self.assertFalse(T.colour_on(Tty(), {"TERM": "dumb"}))


class NeedsTest(Fixture):
    def test_waiting_is_blocked_or_a_review_that_asks_the_owner(self):
        self.assertEqual([t["id"] for t in N.items(self.ts)], ["T-3", "T-4"])

    def test_a_decided_ticket_no_longer_needs_you(self):
        t = self.b.get("T-4")
        t["decision"] = {"verdict": "approve", "text": "", "by": "owner", "at": B.now()}
        self.b._write(t)
        from agentrykit import web
        self.assertEqual([t["id"] for t in N.items(self.b.all())], ["T-3", "T-4"])   # unsigned: not the owner's
        with mock.patch.object(web, "decision_ok", return_value=True):
            self.assertEqual([t["id"] for t in N.items(self.b.all())], ["T-3"])

    def test_one_line_with_the_real_id_and_the_question(self):
        line = N.line(self.ts)
        self.assertTrue(line.startswith("2 need you: "), line)
        self.assertIn('T-3 asks "Stripe or Razorpay for India?"', line)
        self.assertIn("T-4 to review", line)
        self.assertNotIn("T-n", line)
        self.assertNotIn("\n", line)

    def test_singular_and_nothing(self):
        self.assertTrue(N.line([self.b.get("T-3")]).startswith(f"1 needs you: {B.shown('T-3', self.b.key)} asks"))
        self.assertEqual(N.line([self.b.get("T-1")]), "")

    def test_line_fits_the_width(self):
        for w in (30, 48, 80):
            self.assertLessEqual(T.width(N.line(self.ts, width=w)), w)
        self.assertTrue(N.line(self.ts, width=30).startswith(f"2 need you: {B.shown('T-3', self.b.key)}"))

    def test_question_prefers_the_ask_field_and_skips_status_notes(self):
        t = self.b.get("T-3")
        self.assertEqual(N.question(t), "Stripe or Razorpay for India?")
        t["ask"] = "Which\nprovider?"
        self.assertEqual(N.question(t), "Which provider?")


class RowsTest(Fixture):
    def frame(self, width, height=24, **kw):
        return P.frame(self.ts, width=width, height=height, now=NOW, clock="12:00", **kw)

    def test_no_line_is_wider_than_the_pane_at_any_size(self):
        for w in (24, 32, 48, 80, 131):
            for line in self.frame(w):
                self.assertLessEqual(T.width(line), w, (w, line))

    def test_never_more_lines_than_the_pane_is_tall(self):
        for _ in range(40):
            self.b.add("developer", "filler")
        ts = self.b.all()
        for h in (6, 10, 24):
            self.assertLessEqual(len(P.frame(ts, width=32, height=h, now=NOW, clock="12:00")), h)

    def test_80x24_cockpit_keeps_the_blocked_ticket_on_screen(self):
        # 40% of an 80-column window is a 32-column pane: the review's capture lost T-3 off the bottom
        for _ in range(40):
            self.b.add("developer", LONG)
        lines = P.frame(self.b.all(), width=32, height=24, now=NOW, clock="12:00")
        self.assertTrue(any("T-3" in l and "Payments" in l for l in lines), lines)
        self.assertTrue(any(l.startswith(f"2 need you: {B.shown('T-3', self.b.key)}") for l in lines), lines)

    def test_a_long_title_is_cut_with_an_ellipsis_not_wrapped(self):
        row = next(l for l in self.frame(48) if "T-1 " in l)
        self.assertIn("Exploratory test", row)
        self.assertIn("…", row)

    def test_groups_blocked_then_running_then_review_then_queued_then_parked(self):
        ids = [m.group(0) for l in self.frame(48) if (m := re.search(r"T-\d+", l)) and not l.startswith("2 need")]
        self.assertEqual(ids, ["T-3", "T-2", "T-4", "T-1", "T-5"])
        heads = [l for l in self.frame(48) if re.match(r"[A-Z][a-z].* \(\d+\)$", l)]
        self.assertEqual(heads, ["Blocked (1)", "Being worked on (1)", "Built, waiting to ship or for your check (1)",
                                 "Queued (1)", "Parked (waiting on something) (1)"])

    def test_rows_say_who_is_on_them_and_a_blocked_one_says_why(self):
        lines = self.frame(60)
        row = next(l for l in lines if "T-2 " in l)
        self.assertIn("Developer", row)                    # "shop Developer · T-2" without the project or its id
        self.assertNotIn("shop", row)
        i = next(i for i, l in enumerate(lines) if "T-3 " in l and "need" not in l)
        self.assertIn("↳ Stripe or Razorpay for India?", lines[i + 1])
        self.assertIn("developer", next(l for l in lines if "T-1 " in l))   # nobody on it yet: its role

    def test_done_is_one_line_of_ids_and_never_selected(self):
        self.b.add("developer", "Shipped thing")                                # T-6
        self.b.update("T-6", status="done")
        ts = self.b.all()
        now = dt.datetime.now(dt.timezone.utc)
        lines = P.frame(ts, width=48, height=30, now=now, clock="12:00")
        self.assertTrue(any(l.startswith(f"✓ Done (1) T-6") for l in lines), lines)
        self.assertFalse(any("Shipped thing" in l for l in lines))
        v = P.View(lambda: ts, size=lambda: (48, 30), now=lambda: now)
        for _ in range(10):
            v.key("j")
        self.assertNotEqual(v.selected()["id"], "T-6")

    def test_inbox_items_waiting_for_the_assistant_come_first(self):
        lines = self.frame(48, inbox=["dark mode on the web page"])
        i = lines.index("Inbox, waiting for the assistant (1)")
        self.assertEqual(lines[i + 1], "  dark mode on the web page")
        self.assertLess(i, next(n for n, l in enumerate(lines) if l.startswith("Blocked")))

    def test_each_status_has_its_own_mark_so_colour_is_not_the_only_signal(self):
        marks = {P.MARKS[s][0] for s in ("in-progress", "review", "blocked", "new", "parked", "done")}
        self.assertEqual(len(marks), 6)
        row = next(l for l in self.frame(48) if "T-3 " in l and "need you" not in l)
        self.assertTrue(row.startswith(P.MARKS["blocked"][0] + f" T-3 "), row)

    def test_row_ends_with_the_age(self):
        t = dict(self.b.get("T-2"), updated=ago(hours=3))
        self.assertTrue(P.row(t, 48, NOW).rstrip().endswith("3h"))
        self.assertEqual(T.width(P.row(t, 48, NOW)), 48)

    def test_titles_cannot_inject_escapes_or_break_the_row(self):
        t = dict(self.b.get("T-2"), title="evil\x1b[2J\ntitle")
        r = P.row(t, 48, NOW)
        self.assertNotIn("\x1b", r)
        self.assertNotIn("\n", r)

    def test_header_is_your_tasks_and_the_time_and_paused_state(self):
        self.assertTrue(self.frame(48)[0].startswith("YOUR TASKS  12:00"), self.frame(48)[0])
        self.assertNotIn("PAUSED", self.frame(48)[0])
        self.assertIn("PAUSED", self.frame(48, paused=True)[0])
        self.assertIn("PAUSED", self.frame(24, paused=True)[0])

    def test_cost_fits_a_32_column_header(self):
        cost = "cost today $4.20 of $20 cap: ok"
        head = self.frame(32, extra=cost)[0]
        self.assertIn("$4.20", head)
        self.assertLessEqual(len(head), 32)
        self.assertIn(cost, self.frame(80, extra=cost)[0])               # a wide pane keeps the whole line

    def test_footer_names_only_keys_that_work(self):
        foot = self.frame(48)[-1]
        self.assertNotIn("Ctrl-C", foot)
        for key in ("q", "?"):
            self.assertIn(key, foot)
        self.assertEqual(set(P.KEYS) & {"q", "?", "s", "\r", "j", "k"}, {"q", "?", "s", "\r", "j", "k"})

    def test_empty_board_says_what_to_do(self):
        lines = P.frame([], width=48, height=24, now=NOW, clock="12:00")
        text = " ".join(lines)
        self.assertIn("Tell the chat what you want, or press n", text)
        self.assertNotIn("ak add", text)                    # no shell command in the cockpit

    def test_selection_scrolls_into_view(self):
        for _ in range(40):
            self.b.add("developer", "filler")
        ts = P.ordered(self.b.all())
        lines = P.frame(ts, width=40, height=10, now=NOW, clock="12:00", sel=30)
        self.assertTrue(any(ts[30]["id"] + " " in l for l in lines), lines)

    def test_detail_view_wraps_to_the_width_and_shows_how_to_answer(self):
        lines = P.detail(self.b.get("T-3"), width=32, height=24)
        for l in lines:
            self.assertLessEqual(T.width(l), 32, l)
        text = "\n".join(lines)
        self.assertIn("Stripe or Razorpay", text)
        self.assertIn("a answer", lines[-1])


class DrawTest(unittest.TestCase):
    def test_draw_never_clears_the_whole_screen(self):
        out = P.draw(["one", "two"])
        self.assertNotIn("\x1b[2J", out)           # the full clear is what made the old pane flicker
        self.assertTrue(out.startswith("\x1b[H"))
        self.assertEqual(out.count("\x1b[K"), 2)    # each line erases only its own tail
        self.assertTrue(out.endswith("\x1b[J"))
        self.assertFalse(out.endswith("\n\x1b[J"))  # no newline after the last row: nothing scrolls


class KeysTest(Fixture):
    def view(self):
        return P.View(lambda: P.ordered(self.b.all()), size=lambda: (48, 24), now=lambda: NOW)

    def test_j_k_and_arrows_move_the_selection(self):
        v = self.view()
        v.key("j"); v.key("\x1b[B")
        self.assertEqual(v.sel, 2)
        v.key("k"); v.key("\x1b[A"); v.key("k")
        self.assertEqual(v.sel, 0)

    def test_enter_opens_details_and_esc_goes_back(self):
        v = self.view()
        self.assertEqual(v.key("\r"), None)
        self.assertEqual(v.mode, "detail")
        self.assertIn("Stripe or Razorpay", " ".join(" ".join(v.lines()).split()))
        v.key("\x1b")
        self.assertEqual(v.mode, "list")

    def test_question_mark_opens_help_that_explains_the_marks(self):
        v = self.view()
        v.key("?")
        text = "\n".join(v.lines())
        self.assertIn("blocked", text)
        self.assertIn("ak cockpit", text)      # how to get the pane back after q
        v.key("q")                              # q in help goes back, it does not quit
        self.assertEqual(v.mode, "list")

    def test_q_and_ctrl_c_quit(self):
        self.assertEqual(self.view().key("q"), "quit")
        self.assertEqual(self.view().key("\x03"), "quit")

    def test_s_asks_for_settings_and_a_for_an_answer(self):
        self.assertEqual(self.view().key("s"), "settings")
        v = self.view()
        self.assertEqual(v.key("a"), "answer")              # T-3 is selected and blocked
        self.assertEqual(v.selected()["id"], "T-3")
        v.key("j"); v.key("j")                               # running, nothing to answer
        self.assertEqual(v.key("a"), None)

    def test_the_cost_line_shows_in_the_header_when_it_fits(self):
        v = P.View(lambda: self.b.all(), size=lambda: (80, 24), now=lambda: NOW,
                   extra=lambda: "cost today $4.20 of $20 cap: ok")
        self.assertIn("cost today $4.20", v.lines()[0])
        v.size = lambda: (32, 24)
        self.assertLessEqual(T.width(v.lines()[0]), 32)

    def test_unknown_keys_do_nothing(self):
        v = self.view()
        self.assertEqual(v.key("x"), None)
        self.assertEqual((v.mode, v.sel), ("list", 0))


class LoopTest(Fixture):
    def test_ctrl_c_ends_the_loop_cleanly(self):
        out = io.StringIO()

        def keys(_):
            raise KeyboardInterrupt
        rc = P.loop(P.View(lambda: P.ordered(self.b.all()), size=lambda: (48, 24), now=lambda: NOW),
                    every=5, out=out, read_key=keys)
        self.assertEqual(rc, 0)
        self.assertIn("ak cockpit", out.getvalue())
        self.assertNotIn("Traceback", out.getvalue())

    def test_q_ends_the_loop_and_clears_only_the_first_frame(self):
        out = io.StringIO()
        seq = iter(["j", "", "q"])
        rc = P.loop(P.View(lambda: P.ordered(self.b.all()), size=lambda: (48, 24), now=lambda: NOW),
                    every=5, out=out, read_key=lambda _: next(seq))
        self.assertEqual(rc, 0)
        body = out.getvalue().rsplit(P.term.CLEAR, 1)[0]                # the close message clears too
        self.assertEqual(body.count("\x1b[2J"), 1)                        # the first frame
        self.assertTrue(body.startswith(P.term.CLEAR))
        self.assertGreaterEqual(body.count("\x1b[H"), 3)                   # j moved the selection: redrawn

    def test_a_resize_clears_the_pane_once_and_redraws_at_the_new_width(self):
        out = io.StringIO()
        size = [(48, 24)]
        seq = iter(["", "", "", "q"])

        n = [0]

        def key(_):                                    # the pane is dragged to 30 columns after the second frame
            n[0] += 1
            if n[0] == 2:
                size[0] = (30, 24)
            return next(seq)
        rc = P.loop(P.View(lambda: P.ordered(self.b.all()), size=lambda: size[0], now=lambda: NOW),
                    every=5, out=out, read_key=key)
        self.assertEqual(rc, 0)
        frames = out.getvalue().rsplit(P.term.CLEAR, 1)[0].split(P.term.CLEAR)
        self.assertEqual(len(frames), 3)               # first frame, then once after the size changed, no more
        self.assertNotIn("\x1b[2J", frames[2])
        rows = [P.term.clean(x).strip("\r\n") for x in frames[2].split("\x1b[K")]
        self.assertTrue(rows and all(P.term.width(x) <= 30 for x in rows), rows)   # redrawn at the new width
        self.assertTrue(any(P.term.width(P.term.clean(x).strip("\r\n")) > 30 for x in frames[1].split("\x1b[K")))

    def test_a_drag_of_resizes_wakes_the_reader_once_after_it_settles(self):
        import threading
        r, w = os.pipe()
        wr, ww = os.pipe()
        self.addCleanup(lambda: [os.close(x) for x in (r, w, wr, ww)])
        keys = object.__new__(P._Keys)
        keys.fd, keys.wake, keys._pending, keys.resized = r, (wr, ww), [], False

        def drag():                                  # five resizes 40 ms apart, as a dragged border sends them
            for _ in range(5):
                os.write(ww, b"\x1c")
                time.sleep(0.04)
        t = threading.Thread(target=drag)
        start = time.monotonic()
        t.start()
        self.assertEqual(keys.read(5), "")
        t.join()
        self.assertTrue(keys.resized)
        self.assertGreaterEqual(time.monotonic() - start, 0.16 + P.RESIZE_SETTLE - 0.02)
        self.assertLess(time.monotonic() - start, 2)

    def test_plain_output_when_not_a_terminal(self):
        out = io.StringIO()
        P.plain(self.ts, out, now=NOW, clock="12:00")
        self.assertNotIn("\x1b", out.getvalue())
        self.assertIn("T-3", out.getvalue())


class NarrowTest(unittest.TestCase):
    """The cockpit pane is 32 columns in an 80-column window: nothing there may be cut mid-word."""

    def test_help_and_footers_fit_32_columns_uncut(self):
        for line in P.help_lines(32, 40):
            self.assertNotIn("…", line)
            self.assertLessEqual(T.width(line), 32)
        ts = [{"id": f"T-{i}", "title": "x", "status": "new", "updated": "", "created": ""} for i in range(1, 40)]
        for sel in (0, 30):
            foot = P.frame(ts, width=32, height=24, clock="12:00", sel=sel)[-1]
            self.assertNotIn("…", foot)
            self.assertIn("q", foot)
            self.assertIn("? help", foot)

    def test_details_lead_with_the_question(self):
        t = {"id": "T-4", "title": "Payments", "status": "blocked", "priority": "P1", "role": "developer",
             "created": "2026-11-12T00:00", "updated": "2026-11-12T00:00", "scope": "", "details": "",
             "notes": [{"at": "2026-11-12T00:00", "by": "dev", "text": "Stripe or Razorpay?"}]}
        self.assertEqual(P.detail(t, width=32, height=24)[0], "Asks: Stripe or Razorpay?")


class RenderListTest(Fixture):
    def test_ak_list_fits_an_80_column_terminal(self):
        for line in B.render_list(self.ts, width=80).splitlines():
            self.assertLessEqual(T.width(line), 80, line)
        self.assertIn("…", B.render_list(self.ts, width=80))

    def test_piped_list_cuts_a_very_long_title_with_an_ellipsis(self):
        self.assertIn(LONG[:69].rstrip() + "…", B.render_list(self.ts))
        self.assertNotIn(LONG[:70], B.render_list(self.ts))


class QuietPaneTest(unittest.TestCase):
    """A pane reads and draws only when there is something new and somebody to see it."""

    def test_tickets_are_read_again_only_after_a_write_or_half_a_minute(self):
        with tempfile.TemporaryDirectory() as d:
            t, reads = [0.0], []
            fetch = P.when_changed(lambda: reads.append(1) or [{"id": len(reads)}], [d], clock=lambda: t[0])
            for t[0] in (0.0, 5.0, 10.0):
                self.assertEqual(fetch(), [{"id": 1}])
            os.utime(d, ns=(1, 1))                      # a ticket's file was replaced
            self.assertEqual(fetch(), [{"id": 2}])
            t[0] = 41.0                                 # one edited in place
            self.assertEqual(fetch(), [{"id": 3}])

    def test_a_failed_read_is_tried_again(self):
        with tempfile.TemporaryDirectory() as d:
            got = mock.Mock(side_effect=[ValueError("half written"), [1]])
            fetch = P.when_changed(got, [d])
            self.assertRaises(ValueError, fetch)
            self.assertEqual(fetch(), [1])

    def test_a_pane_is_in_sight_in_the_current_window_of_an_attached_session(self):
        with mock.patch.dict(os.environ, {"TMUX_PANE": "%1"}):
            for said, want in (("1 1", True), ("1 0", False), ("0 2", False), ("", True)):
                self.assertEqual(P.in_sight(lambda _argv, s=said: s), want, said)
        with mock.patch.dict(os.environ, {"TMUX_PANE": ""}):
            self.assertTrue(P.in_sight(lambda _argv: "0 0"))


if __name__ == "__main__":
    unittest.main()
