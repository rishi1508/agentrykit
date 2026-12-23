"""Per-ticket tool escalation and the budget.daily_usd_max hard stop."""
import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path

from agentrykit import board as B
from agentrykit import budget as BU
from agentrykit import dispatch as D
from agentrykit import do as DO
from agentrykit import guard
from agentrykit import launch as L
from agentrykit import merge
from agentrykit import toolgrant as TG
from c_helpers import TempRepo, sh

NOW = dt.datetime(2026, 1, 10, 12, 0, tzinfo=dt.timezone.utc)


def cfg(**over):
    from agentrykit import config as C
    d = C.default_tree()
    d["project"]["name"] = "acme-app"
    d["claude"]["config_dir"] = "/acc/one"   # every chat needs a login
    return B.normalise(B._merge(d, over))


def flag(argv, name):
    return next((a.split("=", 1)[1] for a in argv if a.startswith(name + "=")), None)


class ToolGrantTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "state"
        self.root = Path(self.tmp.name) / "repo"
        self.root.mkdir()
        self.board = B.Board(self.state)
        self.t = self.board.add("developer", "fix the notebook", status="in-progress")
        self.tid = self.t["id"]

    def tearDown(self):
        self.tmp.cleanup()

    def tools_flag(self, c):
        env = {"PATH": "/usr/bin", "CLAUDE_CONFIG_DIR": "/x", "HOME": "/home/u"}
        argv, _ = L.build_command(self.root, c, self.state, "developer", ticket=self.tid, base_env=env, message="P")
        return flag(argv, "--tools")

    def test_ask_blocks_for_the_lead_then_grant_requeues_and_next_start_has_the_tool(self):
        c = cfg()
        out, msg = TG.ask(self.board, c, self.tid, ["NotebookEdit"], "the fix is in a notebook", "done A; next B")
        self.assertEqual(out, "asked")
        t = self.board.get(self.tid)
        self.assertEqual(t["status"], "blocked")
        self.assertEqual(t["tool_request"]["tools"], ["NotebookEdit"])
        self.assertEqual(t["checkpoint"]["text"], "done A; next B")
        self.assertIn("NotebookEdit", "\n".join(TG.pending(self.board.all())))
        self.assertNotIn("NotebookEdit", self.tools_flag(c))
        TG.grant(self.board, self.tid)
        t = self.board.get(self.tid)
        self.assertEqual((t["status"], t["owner"], t["tool_request"]), ("triaged", "", {}))
        self.assertEqual(TG.pending(self.board.all()), [])
        self.assertTrue(self.tools_flag(c).endswith(",NotebookEdit"))
        self.assertIn("Bash", self.tools_flag(c))

    def test_auto_grant_from_config_requeues_without_the_lead(self):
        c = cfg(launch={"auto_grant_tools": ["NotebookEdit"]})
        out, _ = TG.ask(self.board, c, self.tid, ["NotebookEdit"], "notebook", "cp")
        self.assertEqual(out, "granted")
        t = self.board.get(self.tid)
        self.assertEqual((t["status"], t["tools"]), ("triaged", ["NotebookEdit"]))
        # a tool outside the auto list still goes to the lead; "*" grants anything
        self.assertEqual(TG.ask(self.board, c, self.tid, ["LSP"], "types", "cp")[0], "asked")
        t2 = self.board.add("developer", "x", status="in-progress")
        self.assertEqual(TG.ask(self.board, cfg(launch={"auto_grant_tools": ["*"]}), t2["id"], ["LSP"], "y", "cp")[0],
                         "granted")

    def test_deny_requeues_with_the_note_and_have_and_validation(self):
        c = cfg()
        self.assertEqual(TG.ask(self.board, c, self.tid, ["Bash"], "x", "cp")[0], "have")
        with self.assertRaises(TG.ToolError):
            TG.ask(self.board, c, self.tid, ["NotebookEdit"], "", "cp")      # no why
        with self.assertRaises(TG.ToolError):
            TG.ask(self.board, c, self.tid, ["NotebookEdit"], "why", "")     # no checkpoint
        with self.assertRaises(TG.ToolError):
            TG.parse_tools(["rm -rf"])
        self.assertEqual(TG.parse_tools(["A,B", "B C"]), ["A", "B", "C"])
        TG.ask(self.board, c, self.tid, ["NotebookEdit"], "why", "cp")
        TG.deny(self.board, self.tid, "use Bash + jq instead")
        t = self.board.get(self.tid)
        self.assertEqual((t["status"], t["tool_request"], t.get("tools")), ("triaged", {}, None))
        self.assertIn("use Bash + jq instead", t["notes"][-2]["text"])
        with self.assertRaises(TG.ToolError):
            TG.deny(self.board, self.tid, "again")

    def test_all_tools_role_needs_no_grant(self):
        c = cfg(launch={"tools": "all"})
        self.assertEqual(TG.ask(self.board, c, self.tid, ["NotebookEdit"], "x", "cp")[0], "have")

    def test_a_worker_cannot_grant_itself(self):
        pol = {"role": "developer"}
        self.assertIsNotNone(guard._settings_violation("ak tools grant T-3 NotebookEdit", pol))
        self.assertIsNotNone(guard._settings_violation("ak tools deny T-3 --note x", pol))
        self.assertIsNone(guard._settings_violation("ak tools ask T-3 NotebookEdit --why x", pol))
        self.assertIsNone(guard._settings_violation("ak tools grant T-3", {"role": "lead"}))


class DispatchBudgetTest(unittest.TestCase):
    def q(self):
        return [{"id": "T-1", "role": "developer", "priority": "P1", "created": "2026-01-10T10:00:00+00:00",
                 "status": "new", "owner": "", "title": "t", "notes": [], "claim": None}]

    def starts(self, inp):
        return [a for a in D.decide(inp) if a.act == "start"]

    def test_cap_stops_new_dispatches(self):
        c = cfg(budget={"daily_usd_max": 20})
        self.assertEqual(len(self.starts(D.Inputs(self.q(), [], [], c, now=NOW, spend_usd=19.99))), 1)
        acts = D.decide(D.Inputs(self.q(), [], [], c, now=NOW, spend_usd=20.0))
        self.assertEqual([a.act for a in acts], ["skip"])
        self.assertIn("daily $ cap reached", acts[0].reason)
        # unknown spend or no cap: never a stop
        self.assertEqual(len(self.starts(D.Inputs(self.q(), [], [], c, now=NOW, spend_usd=None))), 1)
        self.assertEqual(len(self.starts(D.Inputs(self.q(), [], [], cfg(budget={"daily_usd_max": 0}), now=NOW, spend_usd=999))), 1)

    def test_old_daily_usd_key_still_counts(self):
        self.assertEqual(BU.daily_cap({"budget": {"daily_usd": 7}}), 7.0)
        self.assertEqual(BU.daily_cap({"budget": {"daily_usd": 7, "daily_usd_max": 9}}), 9.0)
        self.assertEqual(BU.daily_cap({"budget": {"daily_usd_max": 0}}), 0.0)

    def test_requeued_ticket_with_a_chat_still_running_is_not_started_twice(self):
        run = [D.Running("T-1", "developer", "", "%1")]
        acts = D.decide(D.Inputs(self.q(), [], run, cfg(), now=NOW, live_panes={"%1"}))
        self.assertEqual([a.act for a in acts if a.ticket == "T-1"], ["skip"])


class PacketHintTest(unittest.TestCase):
    def test_lean_roles_are_told_how_to_ask_full_set_roles_are_not(self):
        with tempfile.TemporaryDirectory() as d:
            t = {"id": "T-4", "role": "developer", "priority": "P1", "created": "x", "status": "new", "owner": "",
                 "title": "t", "notes": [], "claim": None, "scope": "", "details": "", "updated": "x"}
            self.assertIn("ak tools ask T-4", D.build_packet(Path(d), cfg(), t, "dev"))
            self.assertNotIn("ak tools ask", D.build_packet(Path(d), cfg(launch={"tools": "all"}), t, "dev"))


class SpendTodayTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_cached_for_a_few_minutes_and_reset_at_midnight(self):
        calls = []

        def scan(since):
            calls.append(since)
            return [{"usd": 3.5}, {"usd": 1.25}]
        at = dt.datetime(2026, 1, 10, 15, 0).astimezone()
        self.assertEqual(BU.spend_today(self.state, {}, self.state, now=at, scan=scan), 4.75)
        self.assertEqual(calls[0].hour, 0)
        BU.spend_today(self.state, {}, self.state, now=at + dt.timedelta(minutes=2), scan=scan)
        self.assertEqual(len(calls), 1)                                   # cache hit
        BU.spend_today(self.state, {}, self.state, now=at + dt.timedelta(minutes=6), scan=scan)
        self.assertEqual(len(calls), 2)                                   # stale
        BU.spend_today(self.state, {}, self.state, now=at + dt.timedelta(days=1), scan=scan)
        self.assertEqual(len(calls), 3)                                   # new day
        self.assertEqual(json.loads((self.state / "spend-today.json").read_text())["usd"], 4.75)

    def test_a_broken_scan_is_unknown_not_a_stop(self):
        def boom(since):
            raise ValueError("bad transcript")
        self.assertIsNone(BU.spend_today(self.state, {}, self.state, scan=boom))
        self.assertEqual(BU.stop_reason(10, None), "")

    def test_status_line(self):
        c = {"budget": {"daily_usd_max": 10, "pace_target_pct": 80}}
        line = lambda usd: BU.status_line(self.state, c, self.state, scan=lambda s: [{"usd": usd}])  # noqa: E731
        self.assertIn("ok", line(2))
        (self.state / "spend-today.json").unlink()
        self.assertIn("past the 80% pace target", line(8.5))
        (self.state / "spend-today.json").unlink()
        self.assertIn("STOPPED", line(10))
        off = BU.status_line(self.state, {"budget": {"daily_usd_max": 0}}, self.state, scan=lambda s: [])
        self.assertIn("cost today", off)   # the line is always there
        self.assertNotIn("cap", off)       # no cap text when the cap is off


class DoToolRestartTest(unittest.TestCase):
    CFG = '[commands]\ngate = "true"\n[worktree]\ndir = "../wt"\n'

    def setUp(self):
        self.repo = TempRepo(self.CFG)
        self.out: list[str] = []

    def tearDown(self):
        self.repo.cleanup()

    def run_do(self, answers, auto=False):
        if auto:
            self.repo.write_config(self.CFG + '[launch]\nauto_grant_tools = ["NotebookEdit"]\n')
        runs = []

        def worker(argv, env, cwd, pidf):
            runs.append(flag(argv, "--tools") or "")
            board = B.Board(self.repo.state)
            tid = env["AGENTRYKIT_TICKET"]
            if len(runs) == 1:
                TG.ask(board, B.kit_config(self.repo.root), tid, ["NotebookEdit"], "notebook", "cp", oneshot=True)
                return 0
            (Path(cwd) / "nb.txt").write_text("ok\n")
            sh("git add -A && git commit -qm work", cwd)
            return 0
        it = iter(answers)
        rc = DO.do(self.repo.root, "edit the notebook", worker=worker, ask=lambda q: next(it),
                   show=lambda wt, main: None, log=self.out.append)
        return rc, runs

    def test_person_allows_the_tool_and_the_worker_restarts_with_it(self):
        rc, runs = self.run_do([True, True])        # allow the tool, then merge
        self.assertEqual(rc, merge.OK, self.out)
        self.assertEqual(len(runs), 2)
        self.assertNotIn("NotebookEdit", runs[0])
        self.assertIn("NotebookEdit", runs[1])

    def test_config_auto_grant_restarts_without_asking(self):
        rc, runs = self.run_do([True], auto=True)   # only the merge question
        self.assertEqual(rc, merge.OK, self.out)
        self.assertIn("NotebookEdit", runs[1])

    def test_refused_tool_does_not_restart(self):
        rc, runs = self.run_do([False])
        self.assertEqual(len(runs), 1)
        self.assertTrue(any("refused" in x for x in self.out))

    def test_do_refuses_to_start_over_the_cap(self):
        BU._cache(self.repo.state).parent.mkdir(parents=True, exist_ok=True)
        BU._cache(self.repo.state).write_text(json.dumps(
            {"day": dt.datetime.now().astimezone().strftime("%Y-%m-%d"),
             "at": dt.datetime.now().astimezone().isoformat(timespec="seconds"), "usd": 50}))
        self.repo.write_config(self.CFG + "[budget]\ndaily_usd_max = 10\n")
        rc = DO.do(self.repo.root, "x", worker=lambda *a: 0, ask=lambda q: True, show=lambda wt, m: None,
                   log=self.out.append)
        self.assertEqual(rc, merge.CANNOT)
        self.assertIn("daily $ cap reached", "\n".join(self.out))
        self.assertEqual(B.Board(self.repo.state).all(), [])


class WatcherCapTest(unittest.TestCase):
    def test_cap_alert_is_urgent_and_separate_from_the_pace_line(self):
        from agentrykit import watcher as W
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            c = {"budget": {"daily_usd_max": 10, "pace_target_pct": 80}}
            st: dict = {}
            items = W.tick(root, c, st, at=NOW, tickets=[], slots_st={}, mem_gb=None, spend_usd=10.5,
                           daily_line=None)
            self.assertEqual([(("daily $ cap reached" in text), urgent) for _, text, urgent, _to in items], [(True, True)])


if __name__ == "__main__":
    unittest.main()
