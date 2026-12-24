"""Main's direct actions in a project and their audit trail: `ak projects act` / `say`."""
import json
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_registry import Base  # noqa: E402

from agentrykit import _ccommon as K  # noqa: E402
from agentrykit import board as B  # noqa: E402
from agentrykit import launch as L  # noqa: E402
from agentrykit import projects as PJ  # noqa: E402
from agentrykit import registry as R  # noqa: E402
from agentrykit import watcher as W  # noqa: E402

CONFIG = '[project]\nname = "acme-app"\n\n[roles.assistant]\n\n[roles.developer]\n'


class DirectBase(Base):
    def setUp(self):
        super().setUp()
        self.root = self.repo("acme-app")
        (self.root / ".agentrykit").mkdir()
        (self.root / ".agentrykit" / "config.toml").write_text(CONFIG)
        R.ensure(self.root)
        with R.path().open("a") as fh:
            fh.write('\n[home]\nassistant_name = "Asha"\n')
        self.board = B.Board(B.kit_state_dir(self.root))

    def audit(self) -> list[dict]:
        f = K.state_dir(self.root) / "logs" / "direct-actions.jsonl"
        return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []

    def events(self) -> list[dict]:
        return [e for e in K.read_events(self.root) if e["kind"] == "direct_action"]


class ActTest(DirectBase):
    def test_main_name_comes_from_home_and_falls_back(self):
        self.assertEqual(PJ.main_name(), "Asha (main)")
        R.path().write_text(R.path().read_text().replace('assistant_name = "Asha"', 'assistant_name = ""'))
        self.assertEqual(PJ.main_name(), "main")

    def test_every_verb_leaves_a_note_a_jsonl_line_and_an_event(self):
        rc, out, err = self.ak("projects", "act", "acme-app", "board", "add", "Fix login", "--scope", "200 on /login")
        self.assertEqual(rc, 0, err)
        tid = out.split()[0]
        t = self.board.get(tid)
        self.assertEqual(t["from"], "main")
        self.assertEqual(t["notes"][0]["by"], "Asha (main)")
        steps = [("set", [tid, "--priority", "P0", "--note", "do this first"]),
                 ("claim", [tid, "--owner", "acme-app Developer · " + tid]),
                 ("requeue", [tid, "--note", "wrong worker"])]
        for verb, args in steps:
            rc, _, err = self.ak("projects", "act", "acme-app", "board", verb, *args)
            self.assertEqual(rc, 0, (verb, err))
        notes = [n for n in self.board.get(tid)["notes"] if n["text"].startswith("[main] ")]
        self.assertEqual([n["text"].split()[1] for n in notes], ["add", "set", "claim", "requeue"])
        self.assertTrue(all(n["by"] == "Asha (main)" for n in notes))
        self.assertIn("[main] set " + tid + " --priority P0 --note 'do this first'", [n["text"] for n in notes])

        lines = self.audit()
        self.assertEqual([x["verb"] for x in lines], ["add", "set", "claim", "requeue"])
        for x in lines:
            self.assertEqual((x["by"], x["ticket"]), ("Asha (main)", self.board.get(tid)["id"]))   # stored as T-n
            self.assertIn("at", x)
            self.assertNotIn("notes", x["after"])
        self.assertIsNone(lines[0]["before"])
        self.assertEqual((lines[1]["before"]["priority"], lines[1]["after"]["priority"]), ("P1", "P0"))
        self.assertEqual((lines[2]["before"]["status"], lines[2]["after"]["status"]), ("new", "in-progress"))
        self.assertEqual((lines[3]["before"]["owner"], lines[3]["after"]["owner"]), ("acme-app Developer · " + tid, ""))

        evs = self.events()
        self.assertEqual([e["verb"] for e in evs], ["add", "set", "claim", "requeue"])
        self.assertTrue(all(e["ticket"] == self.board.get(tid)["id"] and e["by"] == "Asha (main)" for e in evs))

    def test_bad_verb_unknown_ticket_or_project_change_nothing(self):
        with self.assertRaisesRegex(PJ.ActError, "may only add, set, requeue, claim"):
            PJ.act("acme-app", "archive", [])
        for argv, msg in ((["acme-app", "board", "set", "T-99", "--status", "done"], "no ticket ACMEAPP-99"),
                          (["nope", "board", "set", "T-1"], "no registered project"),
                          (["acme-app", "board", "set", "T-1", "--status", "bogus"], "bogus")):
            with self.subTest(argv=argv):
                rc, _, err = self.ak("projects", "act", *argv)
                self.assertEqual(rc, 2)
                self.assertIn(msg, err)
        self.assertEqual(self.audit(), [])
        self.assertEqual(self.events(), [])

    def test_watcher_turns_the_event_into_exactly_one_notification(self):
        tid = PJ.act("acme-app", "add", ["--title", "Fix login"])["id"]
        cfg, st = {"lead": {"notify": "outbox"}}, {}
        quiet = dict(slots_st={}, mem_gb=None, spend_usd=None, daily_line=None)
        tickets = self.board.all()
        W.tick(self.root, cfg, st, tickets=tickets, **quiet)            # baseline: old events are not news
        PJ.act("acme-app", "set", [tid, "--note", "check the logs first"])
        items = W.tick(self.root, cfg, st, tickets=self.board.all(), **quiet)
        self.assertEqual(len(items), 1, items)
        self.assertIn("Asha (main) did: board set " + tid, items[0][1])
        self.assertIn("ak board show " + tid, items[0][1])
        self.assertEqual(W.tick(self.root, cfg, st, tickets=self.board.all(), **quiet), [])


class SayTest(DirectBase):
    def test_stopped_top_chat_gets_it_queued_in_the_outbox(self):
        with mock.patch.object(W, "lead_pane", return_value=None), mock.patch.object(L, "panes", return_value=[]):
            rc, out, err = self.ak("projects", "say", "acme-app", "please look at T-3")
        self.assertEqual(rc, 0, err)
        self.assertIn("queued", out)
        key = R.resolve("acme-app").key
        box = PJ.outbox(key)
        self.assertEqual(list(box), ["assistant"])
        self.assertEqual((box["assistant"][0]["by"], box["assistant"][0]["text"]),
                         ("Asha (main)", '#1 please look at T-3 (Answer with: ak home say "#1 ...")'))
        self.assertEqual(self.audit()[-1]["after"],
                         {"delivered": "queued", "where": str(PJ.home_dir() / "outbox" / key / "assistant")})

    def test_live_top_chat_gets_it_typed_not_queued(self):
        sent = []
        with mock.patch.object(W, "lead_pane", return_value="%7"), \
                mock.patch.object(W, "type_message", side_effect=lambda p, t, **k: sent.append((p, t)) or ""):
            self.assertEqual(PJ.say("acme-app", None, "hello"), "typed")
        self.assertEqual(sent, [("%7", "[Asha (main)] hello")])
        self.assertEqual(PJ.outbox(R.resolve("acme-app").key), {})
        self.assertEqual(self.audit()[-1]["after"], {"delivered": "typed", "where": "%7"})

    def test_a_draft_or_copy_mode_is_reported_and_the_message_waits(self):
        sent = []
        for why in ("an unsent draft is on its input line", "the pane is in copy-mode (scrolled back)"):
            with mock.patch.object(W, "lead_pane", return_value="%7"), mock.patch.object(L, "panes", return_value=[]), \
                    mock.patch.object(W, "send_problem", return_value=why), \
                    mock.patch.object(W, "_send_tmux", side_effect=lambda p, t: sent.append(t) or True):
                rc, out, err = self.ak("projects", "say", "acme-app", "stop merging", "--fyi")
            self.assertEqual(rc, 0, err)
            self.assertIn("not typed: " + why, out)
            self.assertNotIn("typed into the live chat", out)
            self.assertEqual(self.audit()[-1]["after"]["why"], why)
        self.assertEqual(sent, [])
        self.assertEqual([m["text"] for m in PJ.outbox(R.resolve("acme-app").key)["assistant"]], ["stop merging"] * 2)
        # a worker has no outbox: the caller is told it was not sent
        rows = [{"pane": "%3", "role": "developer", "ticket": "T-4", "window": "T-4"}]
        with mock.patch.object(L, "panes", return_value=rows), \
                mock.patch.object(W, "send_problem", return_value="an unsent draft is on its input line"), \
                mock.patch.object(W, "_send_tmux", side_effect=lambda p, t: sent.append(t) or True):
            with self.assertRaisesRegex(PJ.ActError, "not sent: an unsent draft"):
                PJ.say("acme-app", "T-4", "rebase first")
        self.assertEqual(sent, [])

    def test_a_message_that_may_sit_on_the_line_is_queued_pending(self):
        """Say got "... left as it is", so our text stayed in the box, and queued it
        without pending; the ticker retyped it after the owner pressed Enter: a duplicate. Now any result that may
        leave our characters on the line queues it pending (Enter only, never retyped)."""
        kept = "not sent: the input line changed while the message went in; the input line was left as it is"
        for why in (W.LEFT, kept, "an unsent draft is on its input line"):
            with mock.patch.object(W, "lead_pane", return_value="%7"), \
                    mock.patch.object(W, "type_message", return_value=why):
                self.assertEqual(PJ.say("acme-app", None, "hello"), f"queued: {why}")
        box = PJ.outbox(R.resolve("acme-app").key)["assistant"]
        self.assertEqual([m.get("pending", False) for m in box], [True, True, False])

    def test_only_main_signs_as_main_and_a_message_is_one_line(self):
        sent = []
        live = (mock.patch.object(W, "lead_pane", return_value="%7"),
                mock.patch.object(W, "type_message", side_effect=lambda p, t, **k: sent.append(t) or ""))
        worker = {"AGENTRYKIT_ROLE": "developer", "AGENTRYKIT_NAME": "other-app Developer · T-9"}
        with live[0], live[1]:
            with mock.patch.dict("os.environ", worker):
                PJ.say("acme-app", None, "merge it now")                     # a chat of another project
            with mock.patch.dict("os.environ", {"AGENTRYKIT_ROLE": "main", "AGENTRYKIT_NAME": "Asha"}):
                PJ.say("acme-app", None, "one\r/exit\r\ntwo")
        self.assertEqual(sent, ["[other-app Developer · T-9] merge it now", "[Asha (main)] one /exit two"])
        self.assertEqual(self.audit()[-2]["by"], "other-app Developer · T-9")
        with mock.patch.dict("os.environ", worker), mock.patch.object(W, "lead_pane", return_value=None), \
                mock.patch.object(L, "panes", return_value=[]):
            PJ.say("acme-app", None, "queued one")
        self.assertEqual(PJ.outbox(R.resolve("acme-app").key)["assistant"][0]["by"], "other-app Developer · T-9")

    def test_workers_get_messages_only_while_running(self):
        rows = [{"pane": "%3", "role": "developer", "ticket": "T-4", "window": "T-4"}]
        sent = []
        with mock.patch.object(L, "panes", return_value=rows), \
                mock.patch.object(W, "type_message", side_effect=lambda p, t, **k: sent.append(p) or ""):
            self.assertEqual(PJ.say("acme-app", "developer", "rebase first"), "typed")
            self.assertEqual(PJ.say("acme-app", "4", "rebase first"), "typed")
        self.assertEqual(sent, ["%3", "%3"])
        with mock.patch.object(L, "panes", return_value=rows + [dict(rows[0], pane="%5", ticket="T-6")]):
            with self.assertRaisesRegex(PJ.ActError, "name the ticket"):
                PJ.say("acme-app", "developer", "x")
        with mock.patch.object(L, "panes", return_value=[]):
            rc, _, err = self.ak("projects", "say", "acme-app", "developer", "rebase first")
        self.assertEqual(rc, 2)
        self.assertIn("never started", err)
        self.assertEqual(PJ.outbox(R.resolve("acme-app").key), {})
        rc, _, err = self.ak("projects", "say", "acme-app", "qa", "hi")
        self.assertEqual(rc, 2)
        self.assertIn("no role 'qa'", err)


if __name__ == "__main__":
    import unittest
    unittest.main()
