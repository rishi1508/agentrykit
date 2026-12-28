"""The channel: append-only posts with @mentions, verbatim markdown import with an index, search,
the cockpit screen (board pane c), the web route, and the watcher's @mention wake."""
from __future__ import annotations

import datetime as dt
import hashlib
import io
import json
import os
import random
import subprocess
import sys
import time
import unittest
from unittest import mock
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from c_helpers import TempRepo  # noqa: E402
from speed import assert_fast, best_of  # noqa: E402

from agentrykit import boardpane as BP
from agentrykit import palette as P  # noqa: E402
from agentrykit import channel as CH  # noqa: E402
from agentrykit import watcher as W  # noqa: E402
from agentrykit._ccommon import load_config  # noqa: E402

UTC = dt.timezone.utc
T0 = dt.datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
ON = '[schedule]\nquiet_hours = ""\n[channel]\nenabled = true\n'

SAMPLE = """# Channel

Preamble line, before any entry.

## 2026-10-13 01:36 IST — Atlas Developer 2 → @Manager 1 @Ops 1 @Developer 1

First body line.
mail me at a@b.example (not a mention)

## 2026-10-13 01:53 IST — Atlas QA 1 → @Developer 2 @Manager 1
Shots attached.
## 1. A sub-heading inside a post
still the same story
## 2026-10-22 04:06 IST — Atlas Assistant 2 → @Manager URGENT
Payments down.
"""


class Base(unittest.TestCase):
    config = ON

    def setUp(self):
        self.r = TempRepo(self.config)
        self.root = self.r.root
        self.cfg = load_config(self.root)
        self.cfg.setdefault("lead", {})["notify"] = "outbox"

    def tearDown(self):
        self.r.cleanup()


class PostRead(Base):
    def test_post_appends_and_collects_mentions(self):
        e = CH.post(self.root, "need a hand @lead and @qa (cc x@y.example)", sender="dev · T-3", to=["owner"])
        self.assertEqual(e["to"], ["owner", "lead", "qa"])
        CH.post(self.root, "second", sender="qa", urgent=True)
        lines = (CH.channel_dir(self.root) / "channel.jsonl").read_text().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertTrue(json.loads(lines[1])["urgent"])
        self.assertEqual([x["body"] for x in CH.read(self.root)], [e["body"], "second"])

    def test_empty_post_refused(self):
        with self.assertRaises(CH.ChannelError):
            CH.post(self.root, "   ", sender="x")

    def test_filters(self):
        CH.post(self.root, "gate is red", sender="lead", to=["developer"], at="2026-01-01T10:00")
        CH.post(self.root, "fixed the gate", sender="developer · T-9", at="2026-01-01T10:05", urgent=True)
        CH.post(self.root, "lunch", sender="qa", at="2026-01-01T10:06")
        self.assertEqual(len(CH.read(self.root, who="@developer")), 2)       # from or to, prefix, any case
        self.assertEqual([e["body"] for e in CH.read(self.root, q="GATE")], ["gate is red", "fixed the gate"])
        self.assertEqual([e["body"] for e in CH.read(self.root, urgent=True)], ["fixed the gate"])
        self.assertEqual([e["body"] for e in CH.read(self.root, limit=1)], ["lunch"])

    def test_since_is_a_byte_cursor(self):
        got, off = CH.since(self.root, None)
        self.assertEqual(got, [])
        CH.post(self.root, "one", sender="a")
        got, off = CH.since(self.root, off)
        self.assertEqual([e["body"] for e in got], ["one"])
        self.assertEqual(CH.since(self.root, off)[0], [])


class Import(Base):
    def write(self, text: str, name: str = "CHANNEL.md") -> Path:
        p = self.r.base / name
        p.write_text(text)
        return p

    def test_verbatim_copy_and_index(self):
        src = self.write(SAMPLE)
        rep = CH.import_md(self.root, [src])[0]
        arch = CH.channel_dir(self.root) / "archive-channel.md"
        self.assertEqual(arch.read_bytes(), src.read_bytes())
        self.assertEqual(rep["sha256"], hashlib.sha256(src.read_bytes()).hexdigest())
        self.assertEqual(rep["entries"], sum(1 for x in SAMPLE.split("\n") if x.startswith("## ")))
        self.assertEqual(rep["entries"], 4)
        self.assertEqual(rep["parsed_headers"], 3)
        self.assertEqual(rep["preamble_lines"], 4)
        rows = CH.read(self.root, limit=0)
        first = rows[0]
        self.assertEqual((first["at"], first["from"], first["to"]),
                         ("2026-10-13T01:36", "Atlas Developer 2", ["Manager 1", "Ops 1", "Developer 1"]))
        self.assertIn("a@b.example", first["body"])
        sub = next(r for r in rows if r["head"].startswith("1. A sub"))
        self.assertEqual((sub["at"], sub["from"]), ("2026-10-13T01:53", ""))
        last = rows[-1]
        self.assertTrue(last["urgent"])
        self.assertEqual(last["to"], ["Manager"])
        self.assertEqual([r["at"] for r in CH.read(self.root, urgent=True)], ["2026-10-22T04:06"])
        self.assertTrue(all(r["sha_equal"] and r["count_equal"] for r in CH.verify(self.root)))

    def test_reimport_replaces_and_native_posts_stay(self):
        src = self.write(SAMPLE)
        CH.import_md(self.root, [src], name="atlas")
        CH.post(self.root, "native", sender="lead")
        src.write_text(SAMPLE + "## 2026-10-23 09:00 IST — Ops 1 → @Manager 1\nlater\n")
        rep = CH.import_md(self.root, [src], name="atlas")[0]
        self.assertEqual(rep["entries"], 5)
        self.assertEqual(len(CH.read(self.root, limit=0)), 6)
        self.assertEqual(sorted(p.name for p in CH.channel_dir(self.root).glob("archive-*")),
                         ["archive-atlas.jsonl", "archive-atlas.md"])

    def test_verify_sees_a_changed_source(self):
        src = self.write(SAMPLE)
        CH.import_md(self.root, [src])
        src.write_text(SAMPLE + "x\n")
        self.assertFalse(CH.verify(self.root)[0]["sha_equal"])

    def test_missing_file(self):
        with self.assertRaises(CH.ChannelError):
            CH.import_md(self.root, [self.r.base / "nope.md"])

    def test_verify_checks_every_import(self):
        a, b = self.write(SAMPLE), self.r.base / "other.md"
        b.write_text(SAMPLE)
        CH.import_md(self.root, [a], name="one")
        CH.import_md(self.root, [b], name="two")
        CH.import_md(self.root, [a], name="one")              # re-import replaces its own row, keeps the other
        rows = CH.verify(self.root)
        self.assertEqual(sorted(r["archive"] for r in rows), ["archive-one.md", "archive-two.md"])
        self.assertTrue(all(r["sha_equal"] and r["count_equal"] for r in rows))
        b.write_text(SAMPLE + "x\n")                          # an earlier import's source changes: verify sees it
        self.assertEqual({r["archive"]: r["sha_equal"] for r in CH.verify(self.root)},
                         {"archive-one.md": True, "archive-two.md": False})

    def test_big_channel_import_and_search_are_fast(self):
        """A synthetic 14 MB / ~124k-line channel: import < 30 s, a search < 1 s, counts equal."""
        rnd = random.Random(7)
        names = ["Developer 1", "Developer 2", "Manager 3", "QA 1", "Ops 2", "Assistant 3"]
        words = "gate merge ticket shots rebase main board review blocked deploy release fix test".split()
        parts, n, size = ["# Channel\n"], 0, 0
        while size < 14_000_000:
            n += 1
            head = f"## 2026-10-{1 + n % 28:02d} {n % 24:02d}:{n % 60:02d} IST — Atlas {rnd.choice(names)} → " \
                   f"@{rnd.choice(names)}{' URGENT' if n % 97 == 0 else ''}"
            body = "\n".join(" ".join(rnd.choice(words) for _ in range(12)) for _ in range(6))
            parts.append(f"{head}\n\n{body} needle{n}\n")
            size += len(parts[-1]) + 1
        src = self.write("\n".join(parts), "big.md")
        lines = src.read_bytes().count(b"\n")
        self.assertGreater(src.stat().st_size, 13_500_000)
        self.assertGreater(lines, 100_000)
        t = time.monotonic()
        rep = CH.import_md(self.root, [src])[0]
        assert_fast(self, time.monotonic() - t, 30, "import")
        self.assertEqual(rep["entries"], n)
        self.assertEqual(rep["headers"], n)
        self.assertEqual(len(CH.read(self.root, q=f"needle{n // 2} ")), 1)
        assert_fast(self, best_of(lambda: CH.read(self.root, q=f"needle{n // 2} ")), 1.0, "needle search")
        assert_fast(self, best_of(lambda: CH.read(self.root, who="QA", q="rebase deploy", limit=50)), 1.0,
                    "who+words search")
        self.assertTrue(CH.verify(self.root)[0]["count_equal"])


class Wake(Base):
    def once(self, at):
        return W.run_once(self.root, self.cfg, at=at, tickets=[], slots_st={}, mem_gb=None, spend_usd=None,
                          daily_line=None)

    def test_mention_of_a_role_wakes_the_top_chat(self):
        self.once(T0)                                           # the cursor starts at the end
        CH.post(self.root, "please look @lead", sender="developer · T-4")
        sent = self.once(T0 + dt.timedelta(minutes=1))
        self.assertIn("channel @lead from developer · T-4: please look @lead", sent)

    def test_no_role_no_wake_and_urgent_skips_the_window(self):
        self.once(T0)
        CH.post(self.root, "hi @bob", sender="qa")
        self.assertIsNone(self.once(T0 + dt.timedelta(minutes=1)))
        CH.post(self.root, "review this @developer", sender="qa")
        self.assertIsNotNone(self.once(T0 + dt.timedelta(minutes=2)))
        CH.post(self.root, "prod down @all", sender="ops", urgent=True)
        sent = self.once(T0 + dt.timedelta(minutes=3))            # inside the 15-min digest window, still sent
        self.assertIn("prod down", sent)

    def test_imported_entries_never_wake(self):
        self.once(T0)
        p = self.r.base / "c.md"
        p.write_text(SAMPLE.replace("@Manager URGENT", "@lead URGENT"))
        CH.import_md(self.root, [p])
        self.assertIsNone(self.once(T0 + dt.timedelta(minutes=30)))


class LeadWake(Base):
    """With an assistant on top and a separate lead, @lead / @Manager reaches the lead's own pane."""
    config = (ON + '[project]\nname = "Acme"\nuser_type = "team"\n'
              '[roles.assistant]\nkind = "solo"\n[roles.lead]\nkind = "solo"\n[roles.developer]\nkind = "team"\n')

    def setUp(self):
        super().setUp()
        self.cfg["lead"]["notify"] = "auto"
        self.typed: list[tuple[str, str]] = []
        self.ok = True
        self.lead_pane = "%9"
        for target, fn in ((W, "lead_role_pane"), (W, "type_message"), (W, "lead_pane")):
            p = mock.patch.object(target, fn, {
                "lead_role_pane": lambda cfg: self.lead_pane,
                "type_message": lambda pane, text, **k: "" if self.ok and not self.typed.append((pane, text)) else "busy",
                "lead_pane": lambda cfg: "%1"}[fn])
            p.start()
            self.addCleanup(p.stop)

    def once(self, at):
        return W.run_once(self.root, self.cfg, at=at, tickets=[], slots_st={}, mem_gb=None, spend_usd=None,
                          daily_line=None)

    def test_manager_and_lead_wake_the_lead_pane_not_the_top_chat(self):
        self.once(T0)
        CH.post(self.root, "train the batch @Manager", sender="Acme's Assistant")
        CH.post(self.root, "and this @lead", sender="qa")
        self.once(T0 + dt.timedelta(minutes=1))
        self.assertEqual([p for p, _ in self.typed], ["%9"])
        self.assertIn("2 things need you", self.typed[0][1])
        self.assertIn("train the batch", self.typed[0][1])
        CH.post(self.root, "please @assistant", sender="qa")
        self.once(T0 + dt.timedelta(minutes=2))
        self.assertEqual([p for p, _ in self.typed], ["%9", "%1"])     # the top chat's window is its own

    def test_digest_window_per_chat_and_urgent_at_once(self):
        self.once(T0)
        CH.post(self.root, "one @Manager", sender="qa")
        self.once(T0 + dt.timedelta(minutes=1))
        CH.post(self.root, "two @Manager", sender="qa")
        self.once(T0 + dt.timedelta(minutes=2))
        self.assertEqual(len(self.typed), 1)                        # inside the lead's 15-min window: waits
        CH.post(self.root, "P0 @Manager", sender="qa", urgent=True)
        self.once(T0 + dt.timedelta(minutes=3))
        self.assertEqual(len(self.typed), 2)                        # urgent: at once, with what waited
        self.assertIn("two", self.typed[1][1])
        self.assertIn("P0", self.typed[1][1])

    def test_all_wakes_both(self):
        self.once(T0)
        CH.post(self.root, "prod down @all", sender="ops", urgent=True)
        self.once(T0 + dt.timedelta(minutes=1))
        self.assertEqual(sorted(p for p, _ in self.typed), ["%1", "%9"])

    def test_busy_lead_pane_retries_then_falls_back_to_the_top_chat(self):
        self.once(T0)
        self.ok = False
        CH.post(self.root, "look @Manager", sender="qa")
        self.once(T0 + dt.timedelta(minutes=1))
        self.once(T0 + dt.timedelta(minutes=20))
        self.assertEqual(self.typed, [])
        self.ok = True
        self.once(T0 + dt.timedelta(minutes=21))
        self.assertEqual([p for p, _ in self.typed], ["%9"])       # the draft cleared: the lead got it
        self.ok = False
        CH.post(self.root, "again @Manager", sender="qa")
        self.once(T0 + dt.timedelta(minutes=40))
        self.lead_pane = None
        self.ok = True
        self.once(T0 + dt.timedelta(minutes=41))
        self.assertEqual(self.typed[-1][0], "%1")                   # no lead chat: the top chat hears it
        self.assertIn("for the lead; its chat is not running", self.typed[-1][1])

    def test_without_a_separate_lead_everything_reaches_the_top_chat(self):
        cfg = {"roles": {"assistant": {}}, "project": {"user_type": "solo"}}
        self.assertEqual(CH.wakes(cfg, ["Manager"]), ["top"])
        self.assertEqual(CH.wakes(self.cfg, ["Manager", "developer"]), ["top", "lead"])
        self.assertEqual(CH.wakes(self.cfg, []), [])


class Off(Base):
    config = '[schedule]\nquiet_hours = ""\n'

    def test_off_means_no_wake(self):
        W.run_once(self.root, self.cfg, at=T0, tickets=[], slots_st={}, mem_gb=None, spend_usd=None, daily_line=None)
        CH.post(self.root, "x @lead", sender="a")
        self.assertIsNone(W.run_once(self.root, self.cfg, at=T0 + dt.timedelta(hours=1), tickets=[], slots_st={},
                                     mem_gb=None, spend_usd=None, daily_line=None))

    def test_cli_post_refused_when_off(self):
        from agentrykit import cli
        os.environ["AGENTRYKIT_ROOT"] = str(self.root)
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            self.assertEqual(cli.main(["channel", "post", "hi"]), 2)
        self.assertIn("channel.enabled", err.getvalue())


class Cli(Base):
    def test_post_read_search_import_verify(self):
        from agentrykit import cli
        os.environ["AGENTRYKIT_ROOT"] = str(self.root)
        src = self.r.base / "CHANNEL.md"
        src.write_text(SAMPLE)
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            self.assertEqual(cli.main(["channel", "post", "ship it @qa", "--from", "lead", "--urgent"]), 0)
            self.assertEqual(cli.main(["channel", "import", str(src), "--name", "atlas"]), 0)
            self.assertEqual(cli.main(["channel", "verify"]), 0)
            self.assertEqual(cli.main(["channel", "search", "payments"]), 0)
            self.assertEqual(cli.main(["channel", "read", "--who", "qa"]), 0)
        text = out.getvalue()
        self.assertIn("posted", text)
        self.assertIn("4 entries (4 `## ` lines)", text)
        self.assertIn("sha256 equal, entries 4/4 equal", text)
        self.assertIn("Payments down", text)
        self.assertIn("lead → @qa: ship it @qa", text)

    def test_listed_in_help(self):
        from agentrykit import cli
        self.assertIn("channel", cli.build_parser().format_help())


class Screen(Base):
    def view(self):
        return CH.View(self.root, size=lambda: (60, 12))

    def test_board_pane_m_opens_the_channel_and_help_and_palette_list_it(self):
        v = BP.View(lambda: [])
        self.assertEqual(v.key("m"), "palette:view.channel")
        self.assertTrue(any("m  Team channel" in x for x in BP.help_lines(60, 60)))
        self.assertIn("view.channel", [e.name for e in P.search("channel")])

    def test_keys_filter_search_and_footer(self):
        CH.post(self.root, "gate red", sender="lead", to=["developer"], at="2026-01-01T10:00")
        CH.post(self.root, "prod down", sender="ops", urgent=True, at="2026-01-01T10:01")
        v = self.view()
        lines = v.lines()
        self.assertIn("Channel · 2 shown", lines[0])
        self.assertIn("p post", lines[-1])
        self.assertIn("!! ops", lines[2])
        for k, act in (("/", "search"), ("@", "filter"), ("p", "post"), ("w", "web"), ("q", "quit")):
            self.assertEqual(v.key(k), act)
        v.key("u")
        self.assertEqual(len(v.rows), 1)
        v.key("x")
        v.set(who="@developer")
        self.assertEqual([e["body"] for e in v.rows], ["gate red"])
        v.set(who="", q="prod")
        self.assertEqual([e["body"] for e in v.rows], ["prod down"])
        v.key("?")
        self.assertIn("Channel keys", v.lines()[0])

    def test_post_prompt(self):
        v = self.view()
        cfg = {"channel": {"enabled": True}, "project": {"owner": "Robin"}}
        with mock.patch("builtins.input", side_effect=["hello @lead", "y"]):
            msg = CH._prompt(self.root, cfg, v, "post")
        self.assertEqual(msg, "posted (urgent) to @lead")
        e = CH.read(self.root)[-1]
        self.assertEqual((e["from"], e["urgent"]), ("Robin", True))
        self.assertIn("channel.enabled", CH._prompt(self.root, {}, v, "post"))

    def test_import_and_verify_from_the_screen(self):
        v = self.view()
        self.assertEqual((v.key("i"), v.key("v")), ("import", "verify"))
        self.assertEqual(CH._prompt(self.root, {}, v, "verify"), "nothing imported")
        src = self.r.base / "CHANNEL.md"
        src.write_text(SAMPLE)
        with mock.patch("builtins.input", side_effect=[str(src), "atlas"]):
            self.assertIn("imported archive-atlas.md: 4 entries", CH._prompt(self.root, {}, v, "import"))
        self.assertEqual(len(v.rows), 4)
        self.assertEqual(CH._prompt(self.root, {}, v, "verify"), "archive-atlas.md: sha ok, 4/4 ok")


class Web(Base):
    def test_route_and_api(self):
        from agentrykit import registry as R
        from agentrykit import web
        self.assertTrue(web.page_route(["c", "acme-app"]))
        self.assertFalse(web.page_route(["c", "../x"]))
        self.assertTrue(web.PAGE_CHANNEL.is_file())
        CH.post(self.root, "hello @qa \x1b[31mred", sender="lead")
        proj = R.Project(key="acme-app", name="acme-app", root=self.root)
        with mock.patch.object(R, "resolve", return_value=proj):
            got = web._safe(web.channel("acme-app", {"who": ["qa"]}))
        self.assertEqual(got["posts"][0]["to"], ["qa"])
        self.assertNotIn("\x1b", got["posts"][0]["body"])
        with mock.patch.object(R, "resolve", return_value=proj), self.assertRaises(web.WebError):
            web.channel("acme-app", {"limit": ["x"]})


if __name__ == "__main__":
    unittest.main()


class PostBody(Base):
    """The post's body comes from the words or stdin, and posting never hangs on an open stdin."""

    def ak(self, *args, **kw):
        env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
        env["AGENTRYKIT_ROOT"] = str(self.root)
        env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
        return subprocess.run([sys.executable, "-m", "agentrykit", "channel", "post", *args], env=env,
                              capture_output=True, text=True, timeout=30, **kw)

    def bodies(self):
        return [e["body"] for e in CH.read(self.root)]

    def test_words_win_and_an_open_stdin_is_never_read(self):
        r, w = os.pipe()                          # a writer that never writes nor closes (it once hung here)
        try:
            t0 = time.monotonic()
            p = self.ak("--from", "dev", "hello @qa", stdin=r)
            self.assertLess(time.monotonic() - t0, 4)
        finally:
            os.close(r)
            os.close(w)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.bodies(), ["hello @qa"])

    def test_body_on_stdin(self):
        p = self.ak("--from", "dev", input="line one @lead\nline two\n")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.bodies(), ["line one @lead\nline two"])
        self.assertIn("to @lead", p.stdout)

    def test_empty_stdin_is_a_clear_error(self):
        p = self.ak("--from", "dev", stdin=subprocess.DEVNULL)
        self.assertEqual(p.returncode, 2)
        self.assertIn("empty post", p.stderr)
        self.assertEqual(self.bodies(), [])

    def test_open_stdin_with_no_writer_times_out(self):
        r, w = os.pipe()
        try:
            with open(r, closefd=False) as f:
                t0 = time.monotonic()
                self.assertEqual(CH.read_body([], f, wait=0.3), "")
                self.assertLess(time.monotonic() - t0, 2)
                os.write(w, b"partial")           # a writer that writes but never closes: keep what came
                self.assertEqual(CH.read_body([], f, wait=0.3), "partial")
        finally:
            os.close(r)
            os.close(w)

    def test_terminal_stdin_is_not_read(self):
        tty = mock.Mock()
        tty.isatty.return_value = True
        self.assertEqual(CH.read_body([], tty), "")
        tty.fileno.assert_not_called()
        self.assertEqual(CH.read_body(["a", "b"], tty), "a b")

    def test_cli_empty_without_stdin_or_words(self):
        from agentrykit import cli
        os.environ["AGENTRYKIT_ROOT"] = str(self.root)
        err = io.StringIO()
        with mock.patch("sys.stderr", err), mock.patch.object(CH, "read_body", return_value="  "):
            self.assertEqual(cli.main(["channel", "post"]), 2)
        self.assertIn("empty post", err.getvalue())
