"""Board and outbox through `akd` (who may write what).

Peer credentials and the process table are faked as in test_akd.py; the board is a real one in a temp dir.
The two-uid attacks (r3_3_role, r3_5_by, n9_hold as the worker) belong to the boundary harness."""
from __future__ import annotations

import argparse
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import akd, term
from agentrykit import board as B

OWNER, AGENT = 1000, 2001


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.store = akd.LaunchStore(self.tmp / "launches")
        self.refs = {k: akd.ProjectRef(key=k, root=self.tmp / k, state=self.tmp / k / "state", top="assistant")
                     for k in ("p", "q")}
        for r in self.refs.values():
            (r.root).mkdir(parents=True)
        self.boards = {k: B.Board(r.state) for k, r in self.refs.items()}
        self.home = self.tmp / "_home"
        # 1 init; 100 entry pid of launch A; 200 its tool; 110 entry of launch B; 210 its tool; 900 left the tree
        self.table = {1: (0, "1"), 100: (1, "41"), 200: (100, "42"), 110: (1, "51"), 210: (110, "52"),
                      900: (1, "90")}
        self.broker = akd.Broker(store=self.store, owner_uid=OWNER, agent_uid=AGENT, gate_uid=None,
                                 proc_info=self.table.get, projects=self.project, home=lambda: self.home)
        env = mock.patch.dict("os.environ", {"AGENTRYKIT_NAME": "", "AGENTRYKIT_ROLE": ""})
        env.start()
        self.addCleanup(env.stop)
        self.t1 = self.boards["p"].add("developer", "first", by="seed")["id"]
        self.t2 = self.boards["p"].add("developer", "second", by="seed")["id"]
        self.q1 = self.boards["q"].add("developer", "other project", by="seed")["id"]

    def project(self, text):
        if text not in self.refs:
            raise LookupError(f"no project {text}")
        return self.refs[text]

    def launch(self, role="developer", ticket=None, project="p", entry=100):
        rec = self.store.create(role=role, ticket=self.t1 if ticket is None else ticket, number="4", project=project)
        r = self.ask(entry, AGENT, {"op": "launch.get", "id": rec["id"]})
        self.assertTrue(r["ok"], r)
        return rec

    def ask(self, pid, uid, req) -> dict:
        return json.loads(self.broker.handle_line(akd.Peer(pid=pid, uid=uid),
                                                  json.dumps({"v": 1, **req}).encode()))

    def agent(self, req, pid=200):
        return self.ask(pid, AGENT, req)

    def set(self, ticket, pid=200, **kw):
        return self.agent({"op": "board.write", "verb": "set", "ticket": ticket, **kw}, pid=pid)


class ByFromLaunchTest(Base):
    def test_a_note_is_signed_with_the_launch_name_never_the_request(self):
        self.launch()
        r = self.set(self.t1, note="done the thing", by="the owner (web)", status="review")
        self.assertTrue(r["ok"], r)
        notes = self.boards["p"].get(self.t1)["notes"]
        self.assertEqual({n["by"] for n in notes[-2:]}, {"Developer 4 · " + self.t1})
        self.assertEqual(r["by"], "Developer 4 · " + self.t1)

    def test_role_and_ticket_in_the_request_change_nothing(self):
        # r3_3_role, contract form: the request (and the env) claim reviewer on T-2; akd reads the launch
        self.launch(role="developer", ticket=self.t1)
        with mock.patch.dict("os.environ", {"AGENTRYKIT_ROLE": "reviewer", "AGENTRYKIT_NAME": "Reviewer"}):
            r = self.set(self.t2, status="done", role="reviewer", rec={"role": "lead"})
        self.assertFalse(r["ok"])
        self.assertEqual(self.boards["p"].get(self.t2)["status"], "new")

    def test_main_in_the_env_does_not_make_a_worker_main(self):
        # `AGENTRYKIT_ROLE=main ak projects act … board add` from a worker. akd reads the
        # launch: another project is refused, its own gets a ticket signed as the worker, never as main.
        self.launch(role="developer")
        with mock.patch.dict("os.environ", {"AGENTRYKIT_ROLE": "main", "AGENTRYKIT_NAME": "main"}):
            other = self.agent({"op": "board.write", "verb": "add", "project": "q", "role": "developer",
                                "title": "canary", "by": "main"})
            own = self.agent({"op": "board.write", "verb": "add", "project": "p", "role": "developer",
                              "title": "canary", "by": "main"})
        self.assertFalse(other["ok"])
        self.assertIn("own project only", other["why"])
        self.assertEqual(len(self.boards["q"].all()), 1)
        self.assertTrue(own["ok"], own)
        t = self.boards["p"].get(own["ticket"]["id"])
        self.assertEqual((t["status"], t["from"], t["notes"][0]["by"]), ("new", self.t1, "Developer 4 · " + self.t1))

    def test_an_outbox_line_is_signed_by_akd_and_the_ticker_types_it(self):
        from agentrykit import web
        self.launch()
        r = self.agent({"op": "outbox.write", "text": "please review", "by": "Robin (owner)"})
        self.assertTrue(r["ok"], r)
        lines = [json.loads(x) for x in (self.home / "outbox" / "p" / "assistant").read_text().splitlines()]
        self.assertEqual([(m["by"], m["text"]) for m in lines], [("Developer 4 · " + self.t1, "please review")])
        self.assertTrue(web.message_ok("p", "assistant", lines[0]))
        self.assertNotIn("urgent", lines[0])
        self.assertTrue(self.agent({"op": "outbox.write", "text": "stop", "urgent": True})["ok"])
        last = (self.home / "outbox" / "p" / "assistant").read_text().splitlines()[-1]
        self.assertIs(json.loads(last)["urgent"], True)

    def test_a_launch_role_that_names_the_owner_is_refused(self):
        for role in ("owner-web", "the-owner", "owner"):
            r = self.ask(900, OWNER, {"op": "launch.create", "role": role, "ticket": "T-1"})
            self.assertFalse(r["ok"], role)


class WritePolicyTest(Base):
    """Who may write what, one case per line."""

    def test_worker_note_block_review_parked_on_its_own_ticket(self):
        self.launch(role="developer")
        for st in ("blocked", "review", "parked"):
            r = self.set(self.t1, status=st, note=f"now {st}")
            self.assertTrue(r["ok"], r)
            self.assertEqual(self.boards["p"].get(self.t1)["status"], st)
        self.assertTrue(self.set(self.t1, checkpoint="halfway")["ok"])

    def test_worker_may_not_touch_another_ticket(self):
        self.launch(role="reviewer")
        r = self.set(self.t2, note="hi")
        self.assertFalse(r["ok"])
        self.assertIn("only its own ticket", r["why"])
        self.assertEqual(len(self.boards["p"].get(self.t2)["notes"]), 1)

    def test_worker_may_not_mark_done_or_start_or_change_fields(self):
        self.launch(role="developer")
        for kw in ({"status": "done"}, {"status": "in-progress"}, {"status": "triaged"},
                   {"fields": {"priority": "P0"}}, {"fields": {"owner": "me"}}, {"fields": {"role": "lead"}}):
            r = self.set(self.t1, **kw)
            self.assertFalse(r["ok"], kw)
        self.assertEqual(self.boards["p"].get(self.t1)["status"], "new")

    def test_worker_may_add_a_ticket_for_another_role(self):
        self.launch(role="developer")
        r = self.agent({"op": "board.write", "verb": "add", "role": "qa", "title": "shoot it", "status": "done"})
        self.assertTrue(r["ok"], r)
        t = self.boards["p"].get(r["ticket"]["id"])
        self.assertEqual((t["role"], t["status"], t["from"]), ("qa", "new", self.t1))
        self.assertEqual(t["notes"][0]["by"], "Developer 4 · " + self.t1)

    def test_worker_may_not_requeue_claim_or_take(self):
        self.launch(role="developer")
        for verb in ("requeue", "claim", "take"):
            r = self.agent({"op": "board.write", "verb": verb, "ticket": self.t1})
            self.assertFalse(r["ok"], verb)
            self.assertIn(f"{verb} is not for", r["why"])

    def test_lead_may_finish_requeue_and_claim_in_its_project(self):
        self.launch(role="lead", ticket="T-900")
        self.assertTrue(self.agent({"op": "board.write", "verb": "claim", "ticket": self.t2})["ok"])
        self.assertEqual(self.boards["p"].get(self.t2)["owner"], "Lead 4 · T-900")
        self.assertTrue(self.agent({"op": "board.write", "verb": "requeue", "ticket": self.t2})["ok"])
        self.assertTrue(self.set(self.t1, status="done", fields={"priority": "P0"})["ok"])
        self.assertEqual(self.boards["p"].get(self.t1)["status"], "done")

    def test_lead_never_lifts_a_hold(self):
        held = self.boards["p"].add("developer", "from github", by="seed", hold="owner")["id"]
        self.launch(role="assistant", ticket="T-900")
        for req in ({"verb": "set", "status": "in-progress"}, {"verb": "requeue"}, {"verb": "claim"},
                    {"verb": "take"}):
            r = self.agent({"op": "board.write", "ticket": held, **req})
            self.assertFalse(r["ok"], req)
        self.assertEqual(self.boards["p"].get(held).get("hold"), "owner")

    def _held_status_refused(self, role, ticket, project):
        """A chat may note a held ticket but not change its status to anything, done
        included; the hold stays."""
        held = self.boards[project].add("developer", "from github", by="seed", hold="owner")["id"]
        self.launch(role=role, ticket=ticket, project="" if role == "home" else project)
        for status in ("review", "parked", "blocked", "done"):
            r = self.set(held, status=status, project=project)
            self.assertFalse(r["ok"], status)
        self.assertTrue(self.set(held, note="seen it", project=project)["ok"])
        t = self.boards[project].get(held)
        self.assertEqual((t["status"], t.get("hold")), ("new", "owner"))

    def test_lead_never_changes_a_held_status(self):
        self._held_status_refused("lead", "T-900", "p")

    def test_home_never_changes_a_held_status(self):
        self._held_status_refused("home", "", "q")

    def test_no_chat_writes_in_another_project_but_home(self):
        self.launch(role="lead", ticket="T-900")
        r = self.set(self.q1, note="x", project="q")
        self.assertFalse(r["ok"])
        self.assertIn("own project", r["why"])
        self.assertEqual(len(self.boards["q"].get(self.q1)["notes"]), 1)

    def test_home_acts_in_any_registered_project_logged_but_never_done_or_requeue(self):
        self.launch(role="home", ticket="", project="")
        r = self.set(self.q1, note="from main", status="blocked", project="q")
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.boards["q"].get(self.q1)["notes"][-1]["by"], "Home 4")
        audit = [json.loads(x) for f in self.refs["q"].state.rglob("direct-actions.jsonl")
                 for x in f.read_text().splitlines()]
        self.assertEqual([(a["verb"], a["via"], a["by"]) for a in audit], [("board-set", "akd", "Home 4")])
        self.assertFalse(self.set(self.q1, status="done", project="q")["ok"])
        self.assertFalse(self.agent({"op": "board.write", "verb": "requeue", "ticket": self.q1, "project": "q"})["ok"])
        self.assertFalse(self.set(self.q1, note="x")["ok"])          # home names the project

    def test_unknown_agent_reads_and_writes_nothing(self):
        self.launch()
        r = self.agent({"op": "board.read", "project": "p"}, pid=900)
        self.assertTrue(r["ok"], r)
        self.assertEqual({t["id"] for t in r["tickets"]}, {self.t1, self.t2})
        for req in ({"op": "board.write", "verb": "set", "ticket": self.t1, "note": "x", "project": "p"},
                    {"op": "outbox.write", "text": "x", "project": "p"}):
            r = self.agent(req, pid=900)
            self.assertFalse(r["ok"])
            self.assertIn("unknown agent", r["why"])

    def test_the_owner_writes_directly_not_through_akd(self):
        for req in ({"op": "board.write", "verb": "set", "ticket": self.t1, "note": "x", "project": "p"},
                    {"op": "outbox.write", "text": "x", "project": "p"}):
            r = self.ask(900, OWNER, req)
            self.assertFalse(r["ok"])
            self.assertIn("owner", r["why"])

    def test_a_chat_may_not_name_the_owner_as_ticket_owner(self):
        self.launch(role="lead", ticket="T-900")
        r = self.set(self.t1, fields={"owner": "the Owner​"})
        self.assertFalse(r["ok"])
        self.assertIn("reserved", r["why"])

    def test_bad_shapes_are_refused_not_crashed(self):
        self.launch()
        for req in ({"verb": "rm", "ticket": self.t1}, {"verb": "set", "ticket": "T-99999"},
                    {"verb": "set", "ticket": self.t1, "note": 7}, {"verb": "set", "ticket": self.t1, "fields": []},
                    {"verb": "set", "ticket": self.t1, "note": "x" * (akd.MAX_TEXT + 1)},
                    {"verb": "set", "ticket": self.t1, "project": 3}):
            r = self.agent({"op": "board.write", **req})
            self.assertFalse(r["ok"], req)


class ReadTest(Base):
    def test_an_agent_reads_its_own_project_whatever_it_names(self):
        self.launch(role="developer")
        r = self.agent({"op": "board.read", "ticket": self.t1})
        self.assertEqual(r["ticket"]["title"], "first")
        self.assertFalse(self.agent({"op": "board.read", "project": "q"})["ok"])

    def test_done_is_hidden_unless_all(self):
        self.boards["p"].update(self.t2, status="done", by="seed")
        self.launch()
        self.assertEqual([t["id"] for t in self.agent({"op": "board.read"})["tickets"]], [self.t1])
        self.assertEqual(len(self.agent({"op": "board.read", "all": True})["tickets"]), 2)


class OutboxTest(Base):
    def test_text_is_one_safe_line_and_only_for_the_top_chat(self):
        self.launch()
        r = self.agent({"op": "outbox.write", "text": "a\x1b[2J\x9b31m\nb\r\x07c"})
        self.assertTrue(r["ok"], r)
        m = json.loads((self.home / "outbox" / "p" / "assistant").read_text())
        self.assertEqual(m["text"], "a31m bc")
        self.assertFalse(self.agent({"op": "outbox.write", "text": "x", "to": "developer"})["ok"])
        self.assertFalse(self.agent({"op": "outbox.write", "text": " \x1b[0m "})["ok"])
        self.assertFalse(self.agent({"op": "outbox.write", "text": "x", "project": "q"})["ok"])


class SafeTextTest(unittest.TestCase):
    def test_escapes_and_c0_c1_controls_go_line_breaks_stay(self):
        s = "a\x1b[31mb\x1b]0;title\x07c\x9b2Jd\x00e\x7ff\x85g\nh\ti"
        self.assertEqual(term.safe_text(s), "abc2Jdefg\nh\ti")
        self.assertEqual(term.safe_text("x\ny\tz", lines=False), "xyz")

    def test_ak_board_show_prints_no_escape_an_agent_wrote(self):
        # in strict mode only akd writes the board, and it cleans text; an old or hand-edited file still
        # must not reach the owner's terminal with an escape in its `by` or owner
        with tempfile.TemporaryDirectory() as d:
            b = B.Board(Path(d))
            tid = b.add("developer", "t", by="seed")["id"]
            t = b.get(tid)
            t["notes"].append({"at": t["created"], "by": "dev\x1b]0;pwned\x07", "text": "x"})
            t["owner"] = "o\x9b2J"
            b._write(t)
            a = argparse.Namespace(id=tid, json=False, state=d)
            with mock.patch("sys.stdout.write") as w, mock.patch.object(akd, "agent_side", return_value=False):
                B._cmd_show(a)
            out = "".join(c.args[0] for c in w.call_args_list)
        self.assertNotIn("\x1b", out)
        self.assertNotIn("\x9b", out)
        self.assertIn("dev", out)

    def test_tmux_typing_drops_c1_and_escapes(self):
        from agentrykit import watcher as W
        with mock.patch.object(W, "send_problem", return_value=""), \
                mock.patch.object(W, "_type_line", return_value="") as run:
            self.assertTrue(W._send_tmux("%1", "[Dev] hi\x1b[2J\x9b1;1H\nthere\x07"))
        typed = run.call_args.args[1]
        self.assertEqual(typed, "[Dev] hi1;1H | there")

    def test_web_json_strings_are_safe(self):
        from agentrykit import web
        got = web._safe({"queue": [{"ask": "x\x1b[31my\nz", "n": 3, "ok": True}], "t": ("a\x9bb",)})
        self.assertEqual(got, {"queue": [{"ask": "xy\nz", "n": 3, "ok": True}], "t": ["ab"]})


class ClientTest(unittest.TestCase):
    """As the agent user, `ak board …` and `ak projects say` are requests; nothing is written locally."""

    def setUp(self):
        side = mock.patch.object(akd, "agent_side", return_value=True)
        side.start()
        self.addCleanup(side.stop)
        self.sent = []

    def fake(self, reply):
        def request(req, path=None, timeout=30.0):
            self.sent.append(req)
            return reply(req) if callable(reply) else reply
        return mock.patch.object(akd, "request", side_effect=request)

    def run_ak(self, *argv):
        from agentrykit import cli
        with mock.patch("sys.stdout.write") as w, mock.patch("sys.stderr.write") as e:
            code = cli.main(list(argv))
        return code, "".join(c.args[0] for c in w.call_args_list), "".join(c.args[0] for c in e.call_args_list)

    def test_set_is_a_board_write_without_by(self):
        t = {"id": "T-7", "status": "review"}
        with self.fake({"ok": True, "ticket": t}):
            code, out, _ = self.run_ak("board", "set", "T-7", "--status", "review", "--note", "evidence")
        self.assertEqual((code, out.strip()), (0, "T-7 [review]"))
        self.assertEqual(self.sent, [{"op": "board.write", "verb": "set", "ticket": "T-7", "status": "review",
                                      "note": "evidence", "checkpoint": None, "ask_owner": False, "fields": {}}])

    def test_top_level_add_and_list_go_through_akd(self):
        with self.fake(lambda r: {"ok": True, "ticket": {"id": "T-9", "status": "new"}} if r["op"] == "board.write"
                       else {"ok": True, "tickets": [{"id": "T-9", "status": "new", "priority": "P1",
                                                      "role": "qa", "title": "x\x1b[2J", "owner": ""}]}):
            code, out, _ = self.run_ak("add", "shoot it", "--role", "qa")
            self.assertEqual((code, out.strip()), (0, "T-9"))
            code, out, _ = self.run_ak("list")
        self.assertEqual(code, 0)
        self.assertNotIn("\x1b", out)
        self.assertEqual([r["op"] for r in self.sent], ["board.write", "board.read"])
        self.assertNotIn("by", self.sent[0])

    def test_a_refusal_is_said_and_exits_2(self):
        with self.fake({"ok": False, "why": "done is not for the developer chat"}):
            code, _, err = self.run_ak("board", "set", "T-7", "--status", "done")
        self.assertEqual(code, 2)
        self.assertIn("akd refused: done is not for the developer chat", err)

    def test_verbs_not_open_to_agents_are_refused_locally(self):
        with self.fake({"ok": True}):
            for argv in (("board", "archive"), ("board", "next"), ("release", "T-1")):
                code, _, err = self.run_ak(*argv)
                self.assertEqual(code, 2, argv)
                self.assertIn("not open to agents", err)
        self.assertEqual(self.sent, [])

    def test_akd_down_says_so(self):
        with mock.patch.object(akd, "request", side_effect=akd.AkdDown("akd is not running (No such file)")):
            code, _, err = self.run_ak("board", "show", "T-1")
        self.assertEqual(code, 2)
        self.assertIn("ak akd start", err)

    def test_say_is_an_outbox_write(self):
        from agentrykit import projects as PJ
        with self.fake({"ok": True, "to": "assistant"}):
            self.assertEqual(PJ.say("p", None, "please look"), "queued")
        self.assertEqual(self.sent, [{"op": "outbox.write", "text": "please look", "project": "p"}])
        with self.fake({"ok": True}):
            self.run_ak("projects", "say", "p", "stop", "--urgent")
        self.assertIs(self.sent[-1]["urgent"], True)

    def test_projects_act_is_a_board_write_naming_the_project(self):
        from agentrykit import projects as PJ
        with self.fake({"ok": True, "ticket": {"id": "T-3", "status": "blocked"}}):
            t = PJ.act("q", "set", ["T-3", "--status", "blocked", "--note", "waiting"])
        self.assertEqual(t["id"], "T-3")
        self.assertEqual((self.sent[0]["project"], self.sent[0]["verb"], self.sent[0]["status"]), ("q", "set", "blocked"))

    def test_projects_act_names_the_launch_not_main(self):
        # the agent side once printed "(main)" after a write akd had signed as the worker
        def reply(req):
            if req["op"] == "whoami":
                return {"ok": True, "by": "Developer 4 · T-14"}
            return {"ok": True, "ticket": {"id": "T-19", "status": "new"}}
        with self.fake(reply), mock.patch.dict("os.environ", {"AGENTRYKIT_ROLE": "main"}):
            code, out, _ = self.run_ak("projects", "act", "proj", "board", "add", "--role", "developer",
                                       "--title", "canary")
        self.assertEqual(code, 0)
        self.assertIn("(Developer 4 · T-14)", out)
        self.assertNotIn("main", out)

    def test_the_agent_finds_the_one_owner_socket(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict("os.environ", {"AGENTRYKIT_AKD_SOCK": ""}), \
                mock.patch.object(akd, "SOCK_ROOT", Path(d)):
            (Path(d) / "robin").mkdir()
            (Path(d) / "robin" / "akd.sock").touch()
            self.assertEqual(akd.socket_path(), Path(d) / "robin" / "akd.sock")


if __name__ == "__main__":
    unittest.main()
