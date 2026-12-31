"""Main's direct actions in a project and their audit trail: `ak projects act` / `say`."""
import json
import os
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_registry import Base  # noqa: E402

from agentrykit import _ccommon as K  # noqa: E402
from agentrykit import board as B  # noqa: E402
from agentrykit import home_tick as HT  # noqa: E402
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

    # ---- --urgent, with a stand-in tmux pane
    def urgent(self, screen, nap=None, lost=0, target=(), rows=(), **kw):
        """`ak projects say --urgent` against a stub pane on a fake clock; `nap(n, sent)` runs in the n-th wait."""
        from test_watcher import TestDelivery
        now, naps = [0.0], []
        p, sent = TestDelivery.tmux(None, screen, lost=lost, **kw)

        def sleep(s):
            naps.append(s)
            now[0] += s
            if nap:
                nap(len(naps), sent)
        clock = mock.Mock(monotonic=lambda: now[0], sleep=sleep)
        with p, mock.patch.object(W, "lead_pane", return_value="%7"), mock.patch.object(L, "panes", return_value=list(rows)), \
                mock.patch.object(PJ, "time", clock):
            rc, out, err = self.ak("projects", "say", "acme-app", *target, "stop now", "--fyi", "--urgent")
        return rc, out + err, sent, naps

    def left(self):
        return PJ.outbox(R.resolve("acme-app").key).get("assistant", [])

    def test_urgent_is_typed_once_the_draft_is_gone(self):
        from test_watcher import DRAFT, idle
        free = []
        rc, out, sent, naps = self.urgent(lambda d: idle(d) if free else DRAFT,
                                          lambda n, _: free.append(1) if n == 3 else None)
        self.assertEqual((rc, out.strip()), (0, "typed into the live chat"))
        self.assertEqual(naps, [2.5] * 3)
        self.assertEqual(sent.st["submitted"], ["[Asha (main)] stop now"])
        self.assertEqual(self.left(), [])

    def test_urgent_retries_when_the_input_line_changed(self):
        """Seen once: other keys landed in the line while ours went in."""
        from test_watcher import idle

        def owner_done(n, sent):
            sent.st["draft"] = ""
        real, first = W._type_line, []

        def type_line(target, line, **k):
            if not first:
                first.append(1)
                return "not sent: the input line changed while the message went in; took the message back out"
            return real(target, line, **k)
        with mock.patch.object(W, "_type_line", side_effect=type_line):
            rc, out, sent, naps = self.urgent(idle, owner_done)
        self.assertEqual((rc, out.strip(), naps), (0, "typed into the live chat", [2.5]))
        self.assertEqual(sent.st["submitted"], ["[Asha (main)] stop now"])

    def test_urgent_never_types_over_a_draft_or_into_a_dialog_and_then_waits_first_in_line(self):
        from test_watcher import DRAFT, idle, TestDelivery
        key = R.resolve("acme-app").key
        PJ.queue(key, "assistant", "x", "older")
        for screen, why in ((DRAFT, "draft"), ("Do you want to proceed?\n 1. Yes\n 2. No\n", "no empty input line")):
            rc, out, sent, naps = self.urgent(screen)
            self.assertEqual((rc, list(sent)), (0, []))
            self.assertIn("not typed: ", out)
            self.assertIn(why, out)
            self.assertIn("Queued", out)
            self.assertEqual(sum(naps), 30)
        self.assertEqual(len(self.left()), 3)
        p, sent = TestDelivery.tmux(None, idle)
        with p:
            self.assertEqual(HT._deliver_outbox(key, "assistant", "%7", self.root), 3)
        self.assertEqual(sent.st["submitted"], ["[Asha (main)] stop now"] * 2 + ["[x] older"])
        self.assertEqual(self.left(), [])

    def test_urgent_that_the_ticker_typed_meanwhile_is_not_typed_again(self):
        from test_watcher import DRAFT, idle
        free = []

        def ticker(n, sent):
            free.append(1)
            HT._deliver_outbox(R.resolve("acme-app").key, "assistant", "%7", self.root)
        rc, out, sent, _ = self.urgent(lambda d: idle(d) if free else DRAFT, ticker)
        self.assertEqual((rc, out.strip()), (0, "typed into the live chat"))
        self.assertEqual(sent.st["submitted"], ["[Asha (main)] stop now"])

    def test_urgent_whose_enter_was_lost_is_pasted_once(self):
        from test_watcher import idle
        rc, out, sent, naps = self.urgent(idle, lost=W.SEND_ENTERS)
        self.assertEqual((rc, len(naps)), (0, 1), out)
        self.assertEqual(len([k for k in sent if k[0] == "-l"]), 1)
        self.assertEqual(sent.st["submitted"], ["[Asha (main)] stop now"])

    def test_an_older_message_on_the_line_is_finished_before_the_urgent_one(self):
        from test_watcher import TestDelivery, idle
        key = R.resolve("acme-app").key
        PJ.queue(key, "assistant", "y", "waits")
        PJ.queue(key, "assistant", "x", "on the line", pending=True)
        PJ.queue(key, "assistant", "x", "now", urgent=True)
        p, sent = TestDelivery.tmux(None, idle)
        sent.st["draft"] = "[x] on the line"
        with p:
            HT._deliver_outbox(key, "assistant", "%7", self.root, urgent=True)
        self.assertEqual(sent.st["submitted"], ["[x] on the line", "[x] now"])
        self.assertEqual([m["text"] for m in self.left()], ["waits"])

    def test_what_the_sender_wrote_before_its_urgent_message_goes_in_ahead_of_it(self):
        from test_watcher import TestDelivery, idle
        key = R.resolve("acme-app").key
        for by, text, kw in (("y", "other", {}), ("x", "one", {}), ("x", "two", {}), ("x", "see the two before", {"urgent": True}),
                             ("x", "later", {})):
            PJ.queue(key, "assistant", by, text, **kw)
        for only, want in ((True, ["[x] one", "[x] two", "[x] see the two before"]), (False, ["[y] other", "[x] later"])):
            p, sent = TestDelivery.tmux(None, idle)
            with p:
                HT._deliver_outbox(key, "assistant", "%7", self.root, urgent=only)
            self.assertEqual(sent.st["submitted"], want)
        self.assertEqual(self.left(), [])

    def test_stopping_an_urgent_send_loses_nothing(self):
        from test_watcher import DRAFT

        def ctrl_c(n, sent):
            raise KeyboardInterrupt
        rc, out, sent, _ = self.urgent(DRAFT, ctrl_c)
        self.assertEqual((rc, list(sent)), (0, []))
        self.assertIn("stopped before the next try", out)
        self.assertEqual([m["text"] for m in self.left()], ["stop now"])

    def test_a_ctrl_c_during_a_try_waits_for_its_end(self):
        import signal
        done = []

        def attempt():
            os.kill(os.getpid(), signal.SIGINT)
            done.append(1)
            return ""
        self.assertEqual((PJ._insist(attempt), done), ("", [1]))        # typed, and said so

    def test_urgent_to_a_worker_is_tried_again_and_else_not_sent(self):
        from test_watcher import DRAFT, idle
        rows = [{"pane": "%3", "role": "developer", "ticket": "T-4", "window": "T-4"}]
        free = []
        rc, out, sent, _ = self.urgent(lambda d: idle(d) if free else DRAFT, lambda n, _: free.append(1),
                                       target=("T-4",), rows=rows)
        self.assertEqual((rc, sent.st["submitted"]), (0, ["[Asha (main)] stop now"]), out)
        rc, out, sent, naps = self.urgent(DRAFT, target=("T-4",), rows=rows)
        self.assertEqual((rc, list(sent), sum(naps)), (2, [], 30))
        self.assertIn("not sent: ", out)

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
