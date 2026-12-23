"""Engine and board: status changes, corrupt ticket files, titles and roles, a role that never runs,
limits.review_backlog_max, sync failures, who wrote a note, one machine cap default, the rename check, tmux names
under a non-UTF-8 locale, and the cost on every screen."""
import contextlib
import datetime as dt
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_registry import Base  # noqa: E402

from agentrykit import board as B  # noqa: E402
from agentrykit import budget as BU  # noqa: E402
from agentrykit import capacity as CAP  # noqa: E402
from agentrykit import cockpit as CK  # noqa: E402
from agentrykit import config as C  # noqa: E402
from agentrykit import dispatch as D  # noqa: E402
from agentrykit import home as H  # noqa: E402
from agentrykit import launch as L  # noqa: E402
from agentrykit import registry as R  # noqa: E402
from agentrykit import rename as RN  # noqa: E402
from agentrykit import watcher as W  # noqa: E402
from agentrykit.cli import main  # noqa: E402

NOW = dt.datetime(2026, 1, 10, 12, 0, tzinfo=dt.timezone.utc)


def cfg(**over):
    d = C.default_tree()
    d["project"]["name"] = "acme-app"
    d["claude"]["config_dir"] = "/acc/one"   # every chat needs a login
    return B.normalise(B._merge(d, over))


class BoardBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name)
        self.b = B.Board(self.state)
        self.env = mock.patch.dict(os.environ, {"AGENTRYKIT_STATE_DIR": self.tmp.name})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def ak(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = main(list(argv))
        return rc, out.getvalue(), err.getvalue()


class StatusChangeTest(BoardBase):
    """TEAM-6: a ticket put back in the queue by `set` must be dispatchable again."""

    def test_back_to_new_clears_the_owner_so_it_is_queued_again(self):
        t = self.b.add("developer", "x")
        self.b.claim(t["id"], "acme Developer · T-1", pane="%3")
        for status in ("new", "triaged"):
            self.b.update(t["id"], status="in-progress", owner="acme Developer · T-1")
            got = self.b.update(t["id"], status=status)
            self.assertEqual((got["owner"], got["claim"]), ("", None), status)
            self.assertEqual([q["id"] for q in self.b.queued()], [t["id"]], status)

    def test_a_queued_ticket_cannot_be_given_an_owner(self):
        t = self.b.add("developer", "x")
        with self.assertRaises(B.BoardError) as e:
            self.b.update(t["id"], owner="someone")
        self.assertIn("claim", str(e.exception))
        with self.assertRaises(B.BoardError):
            self.b.update(t["id"], status="triaged", owner="someone")
        self.assertEqual(self.b.get(t["id"])["owner"], "")

    def test_reopening_a_done_ticket_forgets_when_it_was_done(self):
        t = self.b.add("developer", "x")
        self.b.update(t["id"], status="done")
        self.assertIn("done_at", self.b.get(t["id"]))
        self.assertNotIn("done_at", self.b.update(t["id"], status="triaged"))


class CorruptTicketTest(BoardBase):
    """TEAM-7: one broken file gives one plain message everywhere, never a traceback, never silence."""

    def setUp(self):
        super().setUp()
        self.b.add("developer", "good")
        self.b.add("developer", "broken")
        (self.b.dir / "T-2.json").write_text('{"id": "T-2", "title": "bro')

    def test_get_and_update_say_which_file(self):
        for call in (lambda: self.b.get("T-2"), lambda: self.b.update("T-2", note="x"),
                     lambda: self.b.requeue("T-2"), lambda: self.b.claim("T-2", "me")):
            with self.assertRaises(B.BoardError) as e:
                call()
            self.assertIn("T-2.json", str(e.exception))
            self.assertIn("not readable", str(e.exception))

    def test_a_file_that_is_json_but_not_a_ticket(self):
        (self.b.dir / "T-2.json").write_text("[]\n")
        with self.assertRaises(B.BoardError):
            self.b.get("T-2")
        (self.b.dir / "T-2.json").write_text('{"id": "T-2"}\n')
        with self.assertRaises(B.BoardError):
            self.b.get("T-2")
        self.assertEqual([t["id"] for t in self.b.all()], ["T-1"])

    def test_list_keeps_working_and_names_the_broken_file(self):
        self.assertEqual([t["id"] for t in self.b.all()], ["T-1"])
        self.assertEqual(self.b.unreadable(), ["T-2.json"])
        rc, out, err = self.ak("board", "list")
        self.assertEqual(rc, 0)
        self.assertIn("good", out)
        self.assertIn("T-2.json", err)

    def test_cli_show_and_set_exit_2_without_a_traceback(self):
        for argv in (("board", "show", "T-2"), ("board", "set", "T-2", "--note", "x"), ("show", "T-2", "--json")):
            rc, _, err = self.ak(*argv)
            self.assertEqual(rc, 2, argv)
            self.assertIn("T-2.json", err)


class TitleAndRoleTest(BoardBase):
    """TEAM-8: what goes on the board is one clean line, and a role is a plain name."""

    def test_title_is_one_line_without_escapes(self):
        t = self.b.add("developer", "  \x1b[31mred\x1b[0m alert\r\nsecond\tline\x07  ")
        self.assertEqual(t["title"], "red alert second line")
        t = self.b.update(t["id"], title="new\n\x1b]0;evil\x07title")
        self.assertEqual(t["title"], "new title")

    def test_empty_titles_refused(self):
        for title in ("   ", "\n\t", "\x1b[0m"):
            with self.assertRaises(B.BoardError):
                self.b.add("developer", title)
        t = self.b.add("developer", "ok")
        with self.assertRaises(B.BoardError):
            self.b.update(t["id"], title=" \n ")
        self.assertEqual(self.b.get(t["id"])["title"], "ok")

    def test_role_is_a_plain_name(self):
        for role in ("../../etc", "a b", "Dev/ops", ".hidden", "x" * 60, " "):
            with self.assertRaises(B.BoardError, msg=role):
                self.b.add(role, "x")
        t = self.b.add("data-eng_2", "x")
        with self.assertRaises(B.BoardError):
            self.b.update(t["id"], role="../../etc")
        self.assertEqual(self.b.get(t["id"])["role"], "data-eng_2")


class RoleHintTest(BoardBase):
    """A ticket for a role that will never run says so when it is added."""

    def test_unknown_role_is_refused_with_the_roles_that_exist(self):
        rc, out, err = self.ak("add", "x", "--role", "nosuchrole")
        self.assertEqual(rc, 2)
        self.assertIn("nosuchrole", err)
        self.assertIn("developer", err)
        self.assertEqual(self.b.all(), [])

    def test_a_kit_role_that_is_off_is_added_with_a_hint(self):
        rc, out, err = self.ak("add", "check the release", "--role", "qa")
        self.assertEqual((rc, out.strip()), (0, B.shown("T-1", self.b.key)))
        self.assertIn("qa", err)
        self.assertIn("not enabled", err)
        self.assertIn("roles.qa", err)
        rc, _, err = self.ak("add", "x")                       # an enabled role: no noise
        self.assertEqual((rc, err), (0, ""))

    def test_set_role_checks_too(self):
        self.ak("add", "x")
        rc, _, err = self.ak("set", "T-1", "--role", "nosuchrole")
        self.assertEqual(rc, 2)
        self.assertEqual(self.b.get("T-1")["role"], "developer")
        rc, _, err = self.ak("set", "T-1", "--role", "qa")
        self.assertEqual(rc, 0)
        self.assertIn("not enabled", err)


class WhoTest(unittest.TestCase):
    """TEAM-19: a human's notes carry the name teammates know (git user.name), not the login."""

    def test_me_prefers_the_chat_name_then_git_then_login(self):
        with tempfile.TemporaryDirectory() as d:
            subprocess.run(["git", "init", "-q", d], check=True)
            subprocess.run(["git", "-C", d, "config", "user.name", "Asha Rao"], check=True)
            with mock.patch.dict(os.environ, {"AGENTRYKIT_ROOT": d, "USER": "arao"}):
                os.environ.pop("AGENTRYKIT_NAME", None)
                B._git_user.cache_clear()
                self.assertEqual(B.me(), "Asha Rao")
                with mock.patch.dict(os.environ, {"AGENTRYKIT_NAME": "acme Developer · T-1"}):
                    self.assertEqual(B.me(), "acme Developer · T-1")
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(
                os.environ, {"AGENTRYKIT_ROOT": d, "USER": "arao", "GIT_CONFIG_GLOBAL": "/dev/null",
                             "GIT_CONFIG_SYSTEM": "/dev/null"}):
            os.environ.pop("AGENTRYKIT_NAME", None)
            B._git_user.cache_clear()
            self.assertEqual(B.me(), "arao")
        B._git_user.cache_clear()


class ReviewBacklogTest(unittest.TestCase):
    """TEAM-16: limits.review_backlog_max is read: a merging role gets no new ticket past it."""

    def ticket(self, n, status="triaged", role="developer"):
        return {"id": f"T-{n}", "title": "t", "role": role, "status": status, "priority": "P1",
                "created": f"2026-01-10T10:{n:02d}:00+00:00", "updated": "2026-01-10T10:00:00+00:00",
                "owner": "", "claim": None, "notes": []}

    def decide(self, c, reviews, role="developer"):
        hist = [self.ticket(n, "review", role) for n in range(1, reviews + 1)]
        return D.decide(D.Inputs([self.ticket(50, role=role)], [], [], c, now=NOW, history=hist))

    def test_no_start_while_the_review_pile_is_full(self):
        c = cfg(limits={"review_backlog_max": 3, "throughput_cap": False})
        self.assertEqual([a.act for a in self.decide(c, 2)], ["start"])
        acts = self.decide(c, 3)
        self.assertEqual([a.act for a in acts], ["skip"])
        self.assertIn("3 in review", acts[0].reason)
        self.assertIn("review_backlog_max", acts[0].reason)

    def test_zero_is_off_and_other_roles_are_not_held(self):
        off = cfg(limits={"review_backlog_max": 0, "throughput_cap": False})
        self.assertEqual([a.act for a in self.decide(off, 9)], ["start"])
        c = cfg(limits={"review_backlog_max": 3, "throughput_cap": False})
        self.assertEqual([a.act for a in self.decide(c, 9, role="reviewer")], ["start"])

    def test_merged_reviews_waiting_for_a_release_do_not_count(self):
        """Tickets already on main wait only for the owner's release; they never hold new work."""
        c = cfg(limits={"review_backlog_max": 3, "throughput_cap": False})
        hist = [self.ticket(n, "review") for n in range(1, 6)]
        hist[0]["notes"] = [{"at": "x", "by": "m", "text": "on main; Ships in 4.0.10."}]
        hist[1]["notes"] = [{"at": "x", "by": "m", "text": "ready for train t-2 @abc (on main, 0 behind)"}]
        shipped = {"T-3", "T-4"}
        acts = D.decide(D.Inputs([self.ticket(50)], [], [], c, now=NOW, history=hist, shipped=shipped))
        self.assertEqual([a.act for a in acts], ["start"])          # 5 in review, 3 shipped: 2 < 3
        acts = D.decide(D.Inputs([self.ticket(50)], [], [], c, now=NOW, history=hist, shipped={"T-3"}))
        self.assertEqual([a.act for a in acts], ["skip"])           # 3 still wait for review
        self.assertIn("3 in review", acts[0].reason)

    def test_shipped_reviews_reads_merge_events_and_merged_branches(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}

            def git(*a):
                subprocess.run(["git", "-C", d, "-c", "user.name=t", "-c", "user.email=t@t", *a],
                               check=True, capture_output=True, env=env)
            git("init", "-q", "-b", "main")
            git("commit", "-q", "--allow-empty", "-m", "base")
            git("branch", "agentrykit/T-1")                     # merged: its tip is on main
            git("checkout", "-q", "-b", "agentrykit/T-2")
            git("commit", "-q", "--allow-empty", "-m", "work")  # not merged
            git("checkout", "-q", "main")
            c = cfg()
            tk = [self.ticket(n, "review") for n in (1, 2, 3, 4)] + [self.ticket(5, "review", role="reviewer")]
            with mock.patch("agentrykit._ccommon.read_events",
                            return_value=[{"kind": "merged", "tickets": ["T-3"], "ts": "x"}]):
                self.assertEqual(D.shipped_reviews(root, c, tk), {"T-1", "T-3"})

    def test_the_documented_default_is_what_dispatch_uses(self):
        self.assertEqual(C.SCHEMA["limits.review_backlog_max"].default, D.REVIEW_BACKLOG_MAX)
        bare = cfg(limits={"throughput_cap": False})
        bare["limits"].pop("review_backlog_max", None)
        self.assertEqual([a.act for a in self.decide(bare, D.REVIEW_BACKLOG_MAX)], ["skip"])


class SyncFailureTest(unittest.TestCase):
    """TEAM-14: a failing `ak board sync` is said once, and again only when the message changes."""

    CFG = {"board": {"shared": "github", "sync_minutes": 5}}

    def run_sync(self, state, rc, stderr=""):
        done = subprocess.CompletedProcess([], rc, stdout="", stderr=stderr)
        with mock.patch.object(W.subprocess, "run", return_value=done):
            return W.shared_board_once(Path(state), self.CFG, state=Path(state))

    def test_failure_is_reported_once_then_recovery(self):
        with tempfile.TemporaryDirectory() as d:
            first = self.run_sync(d, 2, "ak board sync: gh: not logged in\n")
            self.assertIn("not logged in", first)
            self.assertIn("board sync failed", first)
            self.assertEqual(self.run_sync(d, 2, "ak board sync: gh: not logged in\n"), "")
            self.assertIn("rate limit", self.run_sync(d, 2, "gh: rate limit\n"))
            self.assertIn("works again", self.run_sync(d, 0))
            self.assertEqual(self.run_sync(d, 0), "")

    def test_a_hang_is_a_failure_too(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(
                W.subprocess, "run", side_effect=subprocess.TimeoutExpired("ak", 300)):
            self.assertIn("board sync failed", W.shared_board_once(Path(d), self.CFG, state=Path(d)))

    def test_status_shows_a_standing_failure(self):
        with tempfile.TemporaryDirectory() as d:
            self.run_sync(d, 2, "gh: not logged in\n")
            self.assertIn("not logged in", W.sync_problem(Path(d)))
            self.run_sync(d, 0)
            self.assertEqual(W.sync_problem(Path(d)), "")


class MachineCapTest(unittest.TestCase):
    """One default for the machine cap, the one settings and the docs show."""

    def test_capacity_uses_the_registry_default(self):
        default = R.HOME_FIELDS["max_chats"][1]
        self.assertEqual(CAP.machine_slots(None, {}, NOW), default)
        self.assertEqual(CAP.allot([CAP.Demand("a", queued=20, own_max_chats=20)], None, {}, NOW), {"a": default})


class TmuxLocaleTest(unittest.TestCase):
    """Under LANG=en_IN tmux prints "·" as "_" unless asked for UTF-8, so a re-run of rename
    saw every chat name as different and typed /rename again."""

    def test_every_tmux_call_asks_for_utf8(self):
        done = subprocess.CompletedProcess([], 0, stdout="x · y\n", stderr="")
        with mock.patch.object(L.subprocess, "run", return_value=done) as run, \
                mock.patch.object(L.shutil, "which", return_value="/usr/bin/tmux"):
            L.tmux("list-panes", "-a")
        self.assertEqual(run.call_args[0][0][:3], ["tmux", "-u", "list-panes"])

    @unittest.skipUnless(os.path.exists("/usr/bin/tmux") or os.path.exists("/usr/local/bin/tmux"), "needs tmux")
    def test_a_name_with_a_middle_dot_reads_back_under_a_non_utf8_locale(self):
        d = tempfile.mkdtemp(prefix="akt", dir=os.path.expanduser("~/.cache") if os.path.isdir(
            os.path.expanduser("~/.cache")) else None)
        env = {"TMUX_TMPDIR": d, "LANG": "en_IN", "LC_ALL": "", "LC_CTYPE": ""}
        with mock.patch.dict(os.environ, env):
            os.environ.pop("TMUX", None)
            try:
                L.tmux("new-session", "-d", "-s", "p12", "-x", "80", "-y", "24", "cat")
                L.tmux("set-option", "-p", "-t", "p12", L.OPT_NAME, "acme Developer · T-1")
                self.assertEqual(L.tmux("list-panes", "-t", "p12", "-F", "#{" + L.OPT_NAME + "}").strip(),
                                 "acme Developer · T-1")
            finally:
                L.kill_private_server()
                import shutil
                shutil.rmtree(d, ignore_errors=True)


class RenameCheckTest(Base):
    """The "name is free" check and the write are one step; a name is not a path."""

    CONFIG = '[project]\nname = "{}"\n\n[roles.assistant]\n\n[roles.developer]\n'

    def project(self, name):
        root = self.repo(name)
        (root / ".agentrykit").mkdir()
        (root / ".agentrykit" / "config.toml").write_text(self.CONFIG.format(name))
        R.ensure(root)
        return root

    def setUp(self):
        super().setUp()
        self.a, self.b = self.project("alpha"), self.project("beta")
        p = mock.patch.object(RN, "_sessions", lambda: set())
        p.start()
        self.addCleanup(p.stop)

    def test_names_that_are_paths_or_control_text_are_refused(self):
        for bad in ("../../etc", "a/b", "a\\b", "..", ".hidden", "x\x1b[31m", "a\x00b"):
            with self.assertRaises(RN.RenameError, msg=repr(bad)):
                RN.apply(self.a, bad)
        self.assertEqual(B.kit_config(self.a)["project"]["name"], "alpha")
        self.assertTrue(RN.apply(self.a, "Alpha 2 (web) · v1.5"))

    def test_registry_refuses_a_taken_name_inside_its_lock(self):
        with self.assertRaises(R.RegistryError):
            R.set_name("beta", "ALPHA", unique=True)
        self.assertEqual(R.set_name("beta", "Beta", unique=True).name, "Beta")     # its own name, new case

    def test_two_renames_to_one_name_leave_one_winner(self):
        """The other project takes the name between this rename's check and its first write."""
        real, state = C.set_key, {"raced": False, "other": None}

        def racing_set_key(root, key, value):
            if not state["raced"]:
                state["raced"] = True
                try:
                    RN.apply(self.b, "Same")
                    state["other"] = "renamed"
                except RN.RenameError as e:
                    state["other"] = str(e)
            return real(root, key, value)

        with mock.patch.object(C, "set_key", racing_set_key):
            RN.apply(self.a, "Same")
        names = sorted(p.name for p in R.load())
        self.assertEqual(names, ["Same", "beta"], state)
        self.assertEqual(B.kit_config(self.a)["project"]["name"], "Same")
        self.assertEqual(B.kit_config(self.b)["project"]["name"], "beta")
        self.assertIn("already called", state["other"])


class CostTest(unittest.TestCase):
    """Cost per ticket, per project and today, with the cap, on every screen."""

    RECS = [{"usd": 1.5, "ticket": "T-1"}, {"usd": 0.25, "ticket": "T-1"}, {"usd": 3.0, "ticket": "T-2"},
            {"usd": 0.5, "ticket": "-"}]

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name)
        self.scan = lambda since: self.RECS

    def tearDown(self):
        self.tmp.cleanup()

    def test_today_is_split_by_ticket_and_cached_with_the_total(self):
        d = BU.today(self.state, {}, self.state, now=NOW, scan=self.scan)
        self.assertEqual(d["usd"], 5.25)
        self.assertEqual(d["tickets"], {"T-1": 1.75, "T-2": 3.0})
        boom = lambda since: 1 / 0  # noqa: E731 - the second read must come from the cache
        self.assertEqual(BU.today(self.state, {}, self.state, now=NOW + dt.timedelta(minutes=1), scan=boom), d)
        self.assertEqual(BU.spend_today(self.state, {}, self.state, now=NOW + dt.timedelta(minutes=1), scan=boom), 5.25)

    def test_an_old_cache_without_tickets_still_reads(self):
        (self.state / "spend-today.json").write_text(json.dumps(
            {"day": NOW.astimezone().strftime("%Y-%m-%d"), "at": NOW.astimezone().isoformat(), "usd": 2.0}))
        self.assertEqual(BU.today(self.state, {}, self.state, now=NOW)["tickets"], {})

    def test_the_status_line_always_shows_cost_and_the_cap(self):
        line = BU.status_line(self.state, {"budget": {"daily_usd_max": 20}}, self.state, now=NOW, scan=self.scan)
        self.assertEqual(line, "cost today $5.25 of $20 cap: ok")
        (self.state / "spend-today.json").unlink()
        none = BU.status_line(self.state, {"budget": {"daily_usd_max": 0}}, self.state, now=NOW, scan=self.scan)
        self.assertIn("cost today $5.25", none)
        self.assertNotIn("cap", none)   # no cap text when off

    def test_ticket_lines_most_expensive_first(self):
        lines = BU.ticket_lines(self.state, {}, self.state, now=NOW, scan=self.scan)
        self.assertEqual(lines, ["cost by ticket today: T-2 $3.00 · T-1 $1.75 · other $0.50"])
        self.assertEqual(BU.ticket_lines(self.state, {}, self.state, now=NOW + dt.timedelta(days=1),
                                         scan=lambda s: []), [])

    def test_ak_status_has_the_cost_lines(self):
        BU.today(self.state, {}, self.state, scan=self.scan)             # warm the cache status reads
        with mock.patch.dict(os.environ, {"AGENTRYKIT_STATE_DIR": self.tmp.name}), \
                mock.patch.object(CK.L, "running_workers", lambda cfg: []), \
                mock.patch.object(CK.L, "has_session", lambda cfg: False):
            text = CK.status(self.state, cfg(budget={"daily_usd_max": 20}))
        self.assertIn("cost today $5.25 of $20 cap: ok", text)
        self.assertIn("cost by ticket today: T-2 $3.00", text)

    def test_show_has_the_tickets_cost_today(self):
        b = B.Board(self.state)
        b.add("developer", "x")
        BU.today(self.state, {}, self.state, scan=self.scan)
        with mock.patch.dict(os.environ, {"AGENTRYKIT_STATE_DIR": self.tmp.name}):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(main(["board", "show", "T-1"]), 0)
        self.assertIn("cost today $1.75 est", out.getvalue())

    def test_the_board_pane_footer_is_the_cost_line(self):
        BU.today(self.state, {}, self.state, scan=self.scan)
        with mock.patch.dict(os.environ, {"AGENTRYKIT_STATE_DIR": self.tmp.name}):
            self.assertIn("cost today $5.25", B.cost_footer(self.state))


class HomeCostTest(Base):
    """Polish 8 on Home: each project's cost today in overview.json, and one line on the Home screen."""

    def test_the_ticker_snapshot_carries_cost_and_cap(self):
        from agentrykit import home_tick as HT
        root = self.repo("acme")
        (root / ".agentrykit").mkdir()
        (root / ".agentrykit" / "config.toml").write_text(
            '[project]\nname = "acme"\n\n[roles.developer]\n\n[budget]\ndaily_usd_max = 20\n')
        p, _ = R.ensure(root)
        BU.today(root, {}, B.kit_state_dir(root), scan=lambda s: [{"usd": 2.5, "ticket": "T-1"}])
        with mock.patch.object(W, "lead_pane", lambda cfg: None), mock.patch.object(HT, "_workers", lambda r, c: 0):
            snap = HT.snapshot(p)
        self.assertEqual((snap["cost_today"], snap["daily_cap"]), (2.5, 20.0))


if __name__ == "__main__":
    unittest.main()
