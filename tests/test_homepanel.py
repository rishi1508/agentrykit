"""Home's side pane: it fits every size, says plain sentences, is readable, and opens the right tab."""
import datetime as dt
import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import homepanel as P
from agentrykit import logins
from agentrykit import term

NOW = dt.datetime(2026, 12, 22, 15, 22, tzinfo=dt.timezone(dt.timedelta(hours=5.5)))


def at(day, hour, minute=0):
    return NOW.replace(day=day, hour=hour, minute=minute)


def win(name, left, back, burn=1.0):
    return {"name": name, "left": left, "back": back, "unread": at(22, 9, 10), "burn": burn}


def row(name, state, text):
    return {"project": name, "key": name + "-1", "state": state, "text": text}


def need(name, text, named=False):
    return {"project": name, "key": name + "-1", "text": text, "named": named}


GB = 1 << 30
LOAD = {"mem": {"tests": 3 * GB, "chats": 4.1 * GB, "kit": 1.1 * GB, "other": 4.1 * GB, "free": 18.8 * GB, "total": 31.1 * GB}, "cpu": {"tests": 24, "chats": 12, "kit": 2, "other": 14, "free": 48}}


def data(**kv):
    d = {"now": NOW, "need": [need("docs-site", "Approve a new colour for the sign-in page")],
         "rows": [row("acme-app", P.WORKING, "Card payments"), row("a-project-with-a-long-name", P.WORKING, "Investments value themselves daily"),
                  row("docs-site", P.WAITING, "Next: Intro page")],
         "quiet": 7, "done": 46, "windows": [win("5 hours", 57, at(22, 15, 50)), win("Week", 38, at(27, 13, 30))],
         "pace": "runs out Wed evening", "load": LOAD}
    d.update(kv)
    return d


EMPTY = data(need=[], rows=[], quiet=1, done=0, windows=[], pace="")
CASES = {"usual": data(), "empty": EMPTY,
         "low": data(windows=[win("5 hours", 4, at(22, 15, 50)), win("Week", None, None)], pace=""),
         "many": data(need=[need(f"p{i}", "Answer a question in a-project-with-a-long-name", True) for i in range(9)],
                      rows=[row(f"project-{i}", P.BROKEN if i < 2 else P.WORKING, "Rebuild the नमस्ते search page so it finds names") for i in range(12)])}


def text(d, w, h=60, **k):
    return P.ansi(P.render(d, w, h), colour=False, **k)


class SizeTest(unittest.TestCase):
    def test_every_width_fits_at_any_height(self):
        for name, d in CASES.items():
            for w in range(8, 141):
                for h in (3, 8, 15, 40):
                    lines = P.render(d, w, h)
                    self.assertLessEqual(len(lines), h, (name, w, h))
                    for ln in P.ansi(lines, colour=False):
                        self.assertLessEqual(term.width(ln), w, (name, w, h, ln))

    def test_needs_you_is_never_dropped(self):
        for w in range(16, 121, 3):
            for h in range(6, 61, 4):
                self.assertRegex(text(data(), w, h)[0], "NEEDS YOU|1 needs? you", (w, h))

    def test_words_are_never_cut(self):
        said = " ".join(str(v) for d in (data(),) for r in d["rows"] + d["need"] for v in (r["text"], r["project"]))
        for w in range(26, 121):
            for ln in text(data(), w):
                for word in re.findall(r"([\w-]+)…", ln):
                    if word not in "a-project-with-a-long-name":        # one long word can only be clipped
                        self.assertRegex(said, rf"(?<![\w-]){re.escape(word)}(?![\w-])", (w, ln))

    def test_a_task_that_does_not_fit_beside_its_name_has_its_own_line(self):
        out = text(data(), 40)
        i = next(i for i, ln in enumerate(out) if "a-project-with" in ln)
        self.assertEqual(out[i + 1].strip(), "Investments value themselves daily")

    def test_state_words_show_where_there_is_room(self):
        self.assertRegex("\n".join(text(data(), 40)), r"● acme-app +working\n")
        self.assertRegex("\n".join(text(data(rows=[r for r in data()["rows"] if len(r["project"]) < 12]), 60)), r"○ docs-site +Next: Intro page +waiting")

    def test_a_tall_pane_has_more_air(self):
        self.assertIn("\n\n\n WORKING NOW", "\n".join(text(data(), 40, 50)))
        self.assertNotIn("\n\n\n", "\n".join(text(data(), 40, 24)))

    def test_very_narrow_shows_only_the_three_things(self):
        self.assertEqual([x for x in text(data(), 18) if x], ["1 needs you", "5 hours        57%", "back 15:50", "Week           38%", "back Sun 13:30"])


class WordsTest(unittest.TestCase):
    def test_the_pane_under_a_projects_board(self):
        d = {k: v for k, v in data().items() if k in ("now", "windows", "pace", "load")} | {"part": "usage"}
        for w, h in ((37, 16), (24, 18), (24, 10), (37, 10)):
            with self.subTest(w=w, h=h):
                shown = P.ansi(P.render(d, w, h))
                self.assertLessEqual(len(shown), h)
                self.assertLessEqual(max(map(term.width, shown)), w)
                text = "\n".join(shown)
                for word in ("CLAUDE LEFT", "5 hours", "Week", "back", "THIS COMPUTER", "CPU", "Memory"):
                    self.assertIn(word, text)
                self.assertNotIn("…", text)
                self.assertEqual("AgentryKit itself" in text or "▒ kit" in text, h > 10)

    def test_a_title_is_never_what_he_has_to_do(self):
        t = {"title": "P0 edit path double-quotes: an outbox 'edit'", "status": "blocked"}
        self.assertEqual(P.todo(t, "chat-app"), ("Answer a question in chat-app", True))
        self.assertEqual(P.todo(dict(t, status="review"), "chat-app"), ("Approve a change in chat-app", True))

    def test_a_plain_ask_is_used_and_jargon_is_not(self):
        def ask(s):
            return P.todo({"ask": s, "status": "blocked"}, "docs-site")
        self.assertEqual(ask("Approve a new colour for the sign-in page. Two pictures attached."), ("Approve a new colour for the sign-in page", False))
        self.assertEqual(ask("Sign in to docs-site again."), ("Sign in to docs-site again", True))
        for s in ("OWNER: sign with: ak review T-20 --approve", "Sign the merge approval for commit 9cda452 now", "Check src/app.py",
                  "Done: 24 runs, all pass", "Approve ACME-12", "Check " + "very " * 30 + "long"):
            self.assertEqual(ask(s), ("Answer a question in docs-site", True), s)

    def test_unread_is_said_never_shown_as_zero(self):
        out = "\n".join(text(CASES["low"], 40))
        self.assertIn("not read since 09:10", out)
        self.assertNotIn(" 0%", out)

    def test_empty_home_is_friendly(self):
        out = "\n".join(text(EMPTY, 40))
        for s in ("Nothing needs you", "All quiet", "Not read yet", "Nothing finished yet"):
            self.assertIn(s, out)

    def test_windows_of_the_login_in_use(self):
        R = logins.get().readings_key
        allot = {"at": NOW.isoformat(), "usage": {"source": "status tab (/h/.a)", R: [{"dir": "/h/.a", "read_min_ago": 3}],
                 "windows": [{"name": "five_hour", "used_pct": 43, "resets_at": at(22, 15, 50).isoformat(), "burn_pct_per_h": 9}]}}
        self.assertEqual([(x["name"], x["left"]) for x in P.windows(allot, NOW)], [("5 hours", 57)])
        allot["usage"][R][0]["read_min_ago"] = 300
        self.assertIsNone(P.windows(allot, NOW)[0]["left"])
        self.assertEqual(P.windows(None, NOW), [])


def _rgb(n):
    if n >= 232:
        return (8 + (n - 232) * 10,) * 3
    n -= 16
    return tuple(0 if v == 0 else 55 + 40 * v for v in (n // 36, n // 6 % 6, n % 6))


def _lum(rgb):
    c = [v / 255 for v in rgb]
    c = [v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4 for v in c]
    return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]


class ColourTest(unittest.TestCase):
    BACK = {"dark": ("000000", "1e1e1e", "282c34", "2e3436", "300a24", "002b36", "282a36"),
            "light": ("ffffff", "fdf6e3", "fafafa", "eeeeee", "eff1f5")}

    def test_text_is_readable_on_common_backgrounds(self):
        for theme, backs in self.BACK.items():
            for name in ("green", "amber", "red", "accent", "dim"):
                a = _lum(_rgb(int(P.PALETTE[theme][name].split(";")[-1])))
                for b in backs:
                    c = _lum(bytes.fromhex(b))
                    self.assertGreaterEqual((max(a, c) + .05) / (min(a, c) + .05), 4.5, (theme, name, b))
                    self.assertEqual(P.theme_of("\x1b]11;rgb:%s/%s/%s\x1b\\" % (b[:2] * 2, b[2:4] * 2, b[4:] * 2)), theme)

    def test_no_colour_until_the_terminal_answers(self):
        self.assertEqual(P.theme_of("\x1b[A"), "")
        self.assertNotIn("38;5", "".join(P.ansi(P.render(data(), 40, 50))))


class OpenTest(unittest.TestCase):
    def test_a_click_finds_its_line(self):
        for w in (18, 24, 40, 100):
            lines = P.render(data(), w, 50)
            plain = P.ansi(lines, colour=False)
            for y, ln in enumerate(plain):
                if "57%" in ln:
                    self.assertEqual(P.at(lines, ln.index("57%"), y), P.STATUS, w)
                if "acme-app" in ln:
                    self.assertEqual(P.at(lines, ln.index("acme-app"), y), "acme-app-1", w)
        lines = P.render(data(), 100, 50)
        self.assertEqual(P.at(lines, 3, 0), "")
        self.assertEqual(P.at(lines, 3, 200), "")

    def test_the_picked_line_has_a_sign_without_colour(self):
        lines = [x for x in text(data(), 40, pick="acme-app-1") if "›" in x]
        self.assertTrue(lines and "acme-app" in lines[0], lines)

    def test_opening_switches_the_tab_and_types_nothing(self):
        from agentrykit import apex
        sent = []

        def tmux(*a):
            sent.append(a)
            return "%1\n%2\n" if a[0] == "list-panes" else ""
        wins = [{"id": "@1", "name": "status", "key": ""}, {"id": "@5", "name": "home", "key": "acme-app-1"}]
        with mock.patch.object(apex, "tmux", tmux), mock.patch.object(apex, "_windows", lambda: wins), \
                mock.patch.dict(os.environ, {"TMUX_PANE": "%2"}):
            P.open_target("acme-app-1")
            P.open_target(P.STATUS)
            P.open_target("gone")
        self.assertEqual([a[-1] for a in sent if a[0] == "select-window"], ["=agentrykit-home:@5", "=agentrykit-home:@1"])
        self.assertEqual({a[0] for a in sent}, {"list-panes", "select-pane", "select-window"})


class WidthTest(unittest.TestCase):
    def test_a_click_under_a_projects_board_opens_the_status_tab_where_he_looks(self):
        calls = []

        def tmux(*a):
            calls.append(a)
            if a[0] == "list-clients":
                return "10 agentrykit-acme\n20 agentrykit-home\n30 elsewhere\n"
            return "%7 agentrykit-acme\n%7 agentrykit-home\n%9 elsewhere\n" if "-a" in a else "%5\n%7\n"
        with mock.patch("agentrykit.apex.tmux", tmux), mock.patch.dict(os.environ, {"TMUX_PANE": "%7"}):
            P.open_status()
        self.assertEqual([c for c in calls if c[0].startswith("select")],
                         [("select-pane", "-t", "%5"), ("select-window", "-t", "=agentrykit-home:status")])

    def test_the_mode_is_the_title_and_shift_tab_changes_it(self):
        calls, on = [], [False]

        def toggle(_root):
            on[0] = not on[0]
            return ""
        with mock.patch("agentrykit.apex.tmux", lambda *a: calls.append(a) or ""), mock.patch.dict(os.environ, {"TMUX_PANE": "%7"}), \
                mock.patch("agentrykit.taskbox.mode", lambda _r: (on[0], "default")), mock.patch("agentrykit.taskbox.toggle", toggle):
            m = P.Mode()
            m.show()
            m.show()                # unchanged: tmux is not asked again
            m.change()
        self.assertEqual([c[-1] for c in calls], ["Mode: normal", "AK-47 · no blockers"])

    def test_only_his_own_drag_is_kept(self):
        from agentrykit import apex
        with tempfile.TemporaryDirectory() as t, mock.patch.object(P, "_size_file", lambda: Path(t) / "panel.json"):
            def seen(s, last):
                with mock.patch.object(apex, "tmux", lambda *a: s):
                    return P.keep_size(last)
            self.assertEqual(seen("57 190 52 0", 0), 190)
            self.assertEqual(P.saved_size()["width"], 57)
            seen("30 190 52 0", 190)                                  # dragged
            self.assertEqual(P.saved_size()["width"], 30)
            self.assertEqual(seen("12 100 52 0", 190), 100)           # the terminal shrank
            seen("190 190 52 1", 190)                                 # zoomed
            self.assertEqual(P.saved_size(), {"width": 30, "window": 190, "height": 52})
            (Path(t) / "panel.json").write_text(json.dumps([1]))
            self.assertEqual(P.saved_size(), {})


class AtWorkTest(unittest.TestCase):
    """A project is at work when its chat is, not only when a ticket is claimed."""

    def chats(self, *rows, now=10_000.0):
        with tempfile.TemporaryDirectory() as t:
            for i, r in enumerate(rows):
                (Path(t) / f"{i}.json").write_text(json.dumps({"pid": os.getpid(), "cwd": "/p/acme", "name": "acme's Assistant",
                                                               "statusUpdatedAt": now * 1000, **r}))
            with mock.patch("agentrykit.ccsock.sessions_dirs", return_value=[Path(t)]):
                return P.chats(now)

    def test_a_running_turn_and_a_background_job_count(self):
        root = Path("/p/acme")
        self.assertEqual(P.at_work(root, self.chats({"status": "busy"})), ("turn", "Assistant on a task"))
        self.assertEqual(P.at_work(root, self.chats({"status": "shell"})), ("job", "Background job"))
        self.assertEqual(P.at_work(root, self.chats({"status": "shell"}, {"status": "busy", "name": "x"}))[0], "turn")
        self.assertEqual(P.at_work(root, self.chats({"status": "busy", "cwd": "/p/acme/sub"}))[0], "turn")

    def test_what_does_not_count(self):
        root = Path("/p/acme")
        for c in ({"status": "idle", "statusUpdatedAt": 0}, {"status": "shell", "statusUpdatedAt": -P.JOB_MAX * 1000},
                  {"status": "busy", "cwd": "/p/acme-two"}, {"status": "busy", "pid": 2 ** 22 + 1}, {"status": "busy", "pid": "?"}, {}):
            self.assertEqual(P.at_work(root, self.chats(c)), ("", ""), c)

    def test_a_chat_between_two_turns_keeps_its_row(self):
        self.assertEqual(P.at_work(Path("/p/acme"), self.chats({"status": "idle", "statusUpdatedAt": 9_950_000}))[0], "turn")

    def test_a_planned_step_is_one_parked_for_the_coming_day(self):
        now = dt.datetime.fromisoformat("2026-12-22T16:00:00+05:30")
        def t(at, title="Deploy the bot", status="parked"):
            return {"status": status, "title": title, "wake": {"time": at}}
        self.assertEqual(P.planned([t("2026-12-23T11:00:00+05:30", "Later"), t("2026-12-22T20:04:00+05:30")], now), "20:04 Deploy the bot")
        self.assertEqual(P.planned([t("2026-12-23T11:00:00+05:30")], now), "Tomorrow 11:00 Deploy the bot")
        self.assertEqual(P.planned([t("2026-12-27T13:30:00+05:30"), t("2026-12-22T15:00:00+05:30"), t("bad"),
                                    t("2026-12-22T20:04:00+05:30", status="done"), {"status": "parked", "title": "x"}], now), "")

    def test_which_one_a_project_shows(self):
        now = dt.datetime.fromisoformat("2026-12-22T16:00:00+05:30")
        plan = {"id": "T-1", "status": "parked", "title": "Deploy the bot", "wake": {"time": "2026-12-22T20:04:00+05:30"}, "notes": []}
        claimed = {"id": "T-2", "status": "in-progress", "title": "Card payments", "notes": []}
        p = mock.Mock(key="k", root=Path("/p/acme"), missing=False, paused=False)
        p.name = "acme"
        def show(ts, kind):
            with mock.patch("agentrykit.registry.load", return_value=[p]), mock.patch("agentrykit.web._read", return_value=(0, 0, ts)), \
                    mock.patch.object(P, "chats", return_value=[(p.root, kind, "acme's Assistant")] if kind else []):
                d = P.gather(now)
            return (d["rows"][0]["state"], d["rows"][0]["text"]) if d["rows"] else d["quiet"]
        self.assertEqual(show([], ""), 1)
        self.assertEqual(show([], "turn"), (P.WORKING, "Assistant on a task"))
        self.assertEqual(show([claimed, plan], "turn"), (P.WORKING, "Card payments"))
        self.assertEqual(show([plan], ""), (P.WAITING, "20:04 Deploy the bot"))
        self.assertEqual(show([plan], "job"), (P.WAITING, "20:04 Deploy the bot"))      # the job is the wait for it
        self.assertEqual(show([plan], "turn"), (P.WORKING, "Assistant on a task"))


if __name__ == "__main__":
    unittest.main()
