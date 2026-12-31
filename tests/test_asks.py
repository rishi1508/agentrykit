"""What a project's chat should have told Home reaches it, also when the chat forgets; the list of needs."""
import datetime as dt
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_direct_actions import DirectBase  # noqa: E402

from agentrykit import asks as A  # noqa: E402
from agentrykit import board as B  # noqa: E402
from agentrykit import guard as G  # noqa: E402
from agentrykit import homepanel as HP  # noqa: E402
from agentrykit import owner  # noqa: E402
from agentrykit import projects as PJ  # noqa: E402
from agentrykit import registry as R  # noqa: E402

T0 = dt.datetime(2030, 1, 2, 10, 0).astimezone()


def at(minutes: float) -> dt.datetime:
    return T0 + dt.timedelta(minutes=minutes)


class AsksBase(DirectBase):
    def setUp(self):
        super().setUp()
        self.key = R.load()[0].key
        self.f = self.d / "chat.jsonl"
        A._seen.clear()
        self.clock = mock.patch.object(A, "_now", side_effect=lambda: self.now)
        self.now = T0
        self.clock.start()
        self.addCleanup(self.clock.stop)

    def home_queue(self) -> list[str]:
        return [m["text"] for m in PJ.outbox("_main").get("main", [])]

    def rec(self, o: dict, minute: float) -> None:
        with self.f.open("a") as fh:
            fh.write(json.dumps({**o, "timestamp": at(minute).isoformat()}) + "\n")

    def prompt(self, text: str, minute: float = 0) -> None:
        self.rec({"type": "user", "message": {"role": "user", "content": text}}, minute)

    def reply(self, text: str, minute: float = 1, stop: str = "end_turn") -> None:
        self.rec({"type": "assistant", "message": {"content": [{"type": "text", "text": text}], "stop_reason": stop}}, minute)

    def ask(self, text: str = "is it live?") -> int:
        return A.ask(self.key, "acme-app", "assistant", text)

    def say_home(self, text: str, minute: float) -> None:
        """What `ak home say` leaves behind."""
        self.now = at(minute)
        f = A.home_dir() / "logs" / "home-say.jsonl"
        f.parent.mkdir(parents=True, exist_ok=True)
        with f.open("a") as fh:
            fh.write(json.dumps({"at": at(minute).isoformat(), "verb": "say", "key": self.key}) + "\n")
        A.said(self.key, text, self.now)

    def over(self, minute: float = 2, final: str = "") -> list[str]:
        self.now = at(minute)
        return A.turn_over(self.key, "assistant", self.f, final)


class AnswerTest(AsksBase):
    def test_a_chat_that_forgets_has_its_whole_final_text_sent(self):
        n = self.ask()
        self.prompt(f"[Asha (main)] #{n} is it live?")
        self.reply("Yes, live since nine.\n\nSecond paragraph.")
        self.assertTrue(self.over())
        (m,) = self.home_queue()
        self.assertTrue(m.startswith(f"#{n} (auto"), m)
        self.assertIn("Second paragraph.", m)
        self.assertEqual(A.unanswered(), [])

    def test_the_second_look_at_the_same_turn_sends_nothing(self):
        n = self.ask()
        self.prompt(f"[Asha (main)] #{n} is it live?")
        self.reply("Yes.\nNEEDS: the owner | sign in to the store | 18:00")
        self.over()
        self.over(3)
        self.assertEqual(len(self.home_queue()), 1)
        self.assertEqual(len(A.open_needs()), 1)

    def test_a_long_text_goes_in_full_in_parts(self):
        n = self.ask()
        self.prompt(f"[Asha (main)] #{n} report")
        text = "".join(f"line {i:05d} " for i in range(900))
        self.reply(text)
        self.over()
        ms = self.home_queue()
        self.assertGreater(len(ms), 1)
        self.assertEqual("".join(m.split(") ", 1)[1] for m in ms).strip(), text.strip())

    def test_an_answer_with_the_number_leaves_nothing_to_send(self):
        n = self.ask()
        self.prompt(f"[Asha (main)] #{n} is it live?")
        self.say_home(f"#{n} yes", 1)
        self.reply("Told Home.", 2)
        self.assertEqual(self.over(3), [])
        self.assertEqual((self.home_queue(), A.unanswered()), ([], []))

    def test_an_answer_without_the_number_in_the_same_turn_counts(self):
        n = self.ask()
        self.prompt(f"[Asha (main)] #{n} is it live?")
        self.say_home("yes, live", 1)
        self.assertEqual(len(A.unanswered()), 1)      # not yet: it did not name the number
        self.reply("Told Home.", 2)
        self.over(3)
        self.assertEqual((self.home_queue(), A.unanswered()), ([], []))

    def test_answering_one_of_two_leaves_the_other_open(self):
        a, b = self.ask("one"), self.ask("two")
        self.prompt(f"[Asha (main)] #{a} one")
        self.prompt(f"[Asha (main)] #{b} two", 0.5)
        self.say_home(f"#{a} done", 1)
        self.reply("Two is done too.", 2)
        self.over(3)
        (m,) = self.home_queue()
        self.assertTrue(m.startswith(f"#{b} (auto"), m)

    def test_a_message_queued_into_a_running_turn_is_seen(self):
        n = self.ask()
        self.prompt("work on it")
        self.rec({"type": "attachment", "attachment": {"type": "queued_command",
                                                       "prompt": f"[Asha (main)] #{n} is it live?"}}, 0.5)
        self.reply("It is live.")
        self.over()
        self.assertTrue(self.home_queue()[0].startswith(f"#{n} (auto"))

    def test_an_unfinished_turn_waits(self):
        n = self.ask()
        self.prompt(f"[Asha (main)] #{n} is it live?")
        self.reply("Let me look.", stop="tool_use")
        self.assertEqual(self.over(), [])
        self.assertEqual(len(A.unanswered()), 1)

    def test_a_number_typed_by_someone_else_is_not_an_answer(self):
        n = self.ask()
        A.said("other-12345678", f"#{n} yes", T0)
        self.assertEqual(len(A.unanswered()), 1)

    def test_home_is_told_once_after_15_minutes(self):
        self.ask("the link please")
        self.now = at(14)
        A.tick(self.now)
        self.assertEqual(self.home_queue(), [])
        self.now = at(16)
        A.tick(self.now)
        A.tick(at(17))
        (m,) = self.home_queue()
        self.assertIn("the link please", m)


class NumberTest(AsksBase):
    def say(self, *args, main=True):
        with mock.patch.object(PJ, "signer", return_value=PJ.main_name() if main else "beta Assistant"), \
             mock.patch.object(PJ, "_live_targets", return_value=[]):
            return self.ak("projects", "say", "acme-app", "assistant", "is it live?", *args)

    def queued(self) -> str:
        return PJ.outbox(self.key)["assistant"][0]["text"]

    def test_homes_message_gets_a_number(self):
        rc, _, err = self.say()
        self.assertEqual(rc, 0, err)
        self.assertTrue(self.queued().startswith("#1 is it live?"))
        self.assertEqual([a["n"] for a in A.unanswered()], [1])

    def test_fyi_and_other_senders_get_none(self):
        self.say("--fyi")
        self.assertEqual(self.queued(), "is it live?")
        self.say(main=False)
        self.assertEqual(A.unanswered(), [])

    def test_a_message_that_did_not_go_out_waits_for_no_answer(self):
        with mock.patch.object(PJ, "_send", side_effect=ValueError("no such chat")), \
             self.assertRaises(ValueError):
            self.say()
        self.assertEqual(A.unanswered(), [])


class NeedTest(AsksBase):
    def test_a_needs_line_without_a_word_to_home_is_sent_and_listed(self):
        self.prompt("go on")
        self.reply("Stopped here.\n**NEEDS: the owner | sign in to the store | 18:00**")
        self.over()
        (n,) = A.open_needs()
        self.assertEqual((n["who"], n["what"], n["until"]), ("the owner", "sign in to the store", "18:00"))
        self.assertIn("Stopped here.", self.home_queue()[0])

    def test_a_forgotten_line_is_caught_by_its_words(self):
        self.prompt("go on")
        self.reply("The build is ready. Please sign in to the store so I can go on.")
        self.over()
        self.assertTrue(A.open_needs()[0]["guess"])
        self.assertEqual(len(self.home_queue()), 1)

    def test_usual_words_of_someone_waiting(self):
        for text in ("The install waits until Asha's phone is back.", "The date is still your pick, no rush.",
                     "Publishing needs your yes.", "Which colour do you want?", "Asha should sign in again."):
            self.assertTrue(A.phrase(text), text)

    def test_plain_reports_ask_for_nothing(self):
        for text in ("All done, tests pass.", "Merged. Nothing needed from you.", "NEEDS: nobody | - | -",
                     "I waited for the build; it is green."):
            self.assertEqual((A.needs_lines(text), A.phrase(text)), ([], ""), text)

    def test_the_same_question_in_other_words_is_sent_once_and_guesses_do_not_pile_up(self):
        for i, t in enumerate(("4.0.16 is ready and waits for you to say release.", "Still waiting on your release for 4.0.16.",
                               "Please confirm the colour of the button.", "Should the export hold last year too?",
                               "Please pick a name for the bot.")):
            self.prompt("go on", i * 10)
            self.reply(t, i * 10 + 1)
            self.over(i * 10 + 2)
        self.assertEqual(len(self.home_queue()), 4)
        self.assertEqual(len(A.open_needs()), A.GUESSES)

    def turn(self, text: str, minute: float) -> None:
        self.prompt("go on", minute)
        self.reply(text, minute + 1)
        self.over(minute + 2)
        self.over(minute + 3)           # the ticker's second look at the same turn

    def test_a_text_that_says_nothing_is_needed_is_sent_but_opens_no_need(self):
        texts = ("Nothing new needs you: this alert was for the refund fix I already reported.\n\n- **Imprint "
                 "correction:** it's ready and waiting for Asha's yes. It needs no extra test run on the main branch.\n"
                 "- **Next:** the search fix (T-1328) takes the first free developer place.",
                 "Nothing needs you or Asha here. Five of the six were already handled.\n\nThe one test account that "
                 "opted out stays off after updating.\n\nThe imprint correction still waits for Asha's yes.",
                 "Merged, nothing is red.\nNothing needed.\nThe colour waits for your pick.")
        texts += ("I'm back up. Nothing is running and nothing is broken.\n\n- **Work:** one ticket is parked. It waits "
                  "for Asha's decision after 31 December.\n\nNothing for you to do. This chat can be closed.",
                  "I'm back, nothing to do. The colour waits for your pick.")
        for i, t in enumerate(texts):
            self.turn(t, i * 10)
        self.assertEqual(A.open_needs(), [])
        self.assertEqual(len(self.home_queue()), 5)
        self.assertIn("it says that nothing is needed, so no new need) Nothing new needs you", self.home_queue()[0])

    def test_in_doubt_a_need_is_opened(self):
        for i, t in enumerate(("Nothing else needs you. The sign-in waits for you.",
                               "Nothing needs you until 18:00. Then the release waits for your yes.",
                               "Nothing needs you here. Please sign in to the store.",
                               "Nothing needs you here. The release waits for your yes by 18:00.",
                               "Nothing needed from the server. The export waits for your answer.",
                               "Nothing needs you here. Which colour do you want?",
                               "Nothing to do until 18:00. Then the export waits for your yes.",
                               "Nothing for you to do. The export waits for your yes after the test, by 18:00.",
                               "Deploying needs Asha's word, but going back after a failure doesn't.")):
            with self.subTest(t):
                self.turn(t, i * 10)
                self.assertEqual(len(A.open_needs()), 1)
                A.close(A.open_needs()[0]["n"], "test")

    def test_still_waiting_is_linked_to_the_open_need(self):
        self.turn("The text of the help page waits for Asha's answer.", 0)
        self.turn("**One thing waits for your yes, through the Assistant:** a live test of about 10 dollars to see how the "
                  "coach really answers with the new instructions (T-1325). Nobody will run it before you agree.", 10)
        self.turn("The new wording (T-1325) is back, with both safety gaps closed.\n\nThe paid test with the real "
                  "coach hasn't run and still waits for Asha's yes.\n\nT-1326 and T-1327 have both started.", 20)
        self.assertEqual([n["n"] for n in A.open_needs()], [1, 2])
        self.assertEqual(len(self.home_queue()), 3)
        self.assertIn("(auto: something waits; already on your list as need 2) The new wording", self.home_queue()[2])

    def test_still_waiting_for_something_else_is_a_new_need(self):
        self.turn("One thing waits for your yes: a live test of the coach (T-1325).", 0)
        self.turn("T-1325 is back. The imprint correction still waits for Asha's yes.", 10)
        self.turn("T-1325 is back. The live test of the scanner (T-1329) still waits for your yes.", 20)
        self.assertEqual(len(A.open_needs()), 3)

    def test_a_new_request_beside_a_repeated_one_is_a_need(self):
        self.turn("One thing waits for your yes: a live test of the coach (T-1325).", 0)
        self.turn("The live test of the coach still waits for your yes. Please sign in to the store.", 10)
        self.assertEqual(A.open_needs()[-1]["what"], "Please sign in to the store.")

    def test_a_heading_takes_its_first_line_along(self):
        self.assertEqual(A.phrase("Done.\n**Waiting on you:**\n- the final link"), "Waiting on you: - the final link")

    def test_the_same_need_again_is_not_sent_again(self):
        for i in (0, 10):
            self.prompt("go on", i)
            self.reply(f"Round {i}.\nNEEDS: the owner | sign in to the store | 18:00", i + 1)
            self.over(i + 2)
        self.assertEqual((len(self.home_queue()), len(A.open_needs())), (1, 1))

    def test_a_closed_need_is_not_opened_by_the_same_text(self):
        self.prompt("go on")
        self.reply("NEEDS: the owner | sign in to the store | 18:00")
        self.over()
        A.close(1, "Asha (main)")
        self.over(3)
        self.assertEqual(A.open_needs(), [])

    def test_a_need_told_with_home_say_is_listed_and_not_sent_twice(self):
        self.prompt("go on")
        line = "NEEDS: the owner | sign in to the store | 18:00"
        self.say_home(f"stopped.\n{line}", 1)
        self.reply(f"Told Home.\n{line}", 2)
        self.over(3)
        self.assertEqual((len(A.open_needs()), self.home_queue()), (1, []))

    def test_another_project_cannot_close_it(self):
        A.said(self.key, "NEEDS: the owner | a yes | 18:00", T0)
        with self.assertRaises(ValueError):
            A.close(1, "beta", key="beta-12345678")
        self.assertEqual(A.close(1, "acme-app", key=self.key)["state"], "closed")

    def test_reminded_every_hour_until_closed_and_before_it_runs_out_never_on_slack(self):
        box = A.home_dir() / "slack-outbox"
        box.mkdir(parents=True)
        A.said(self.key, "NEEDS: the owner | a yes | 13:00", T0)
        A.tick(at(59))
        self.assertEqual((self.home_queue(), list(box.iterdir())), ([], []))
        A.tick(at(61))
        self.assertEqual(len(self.home_queue()), 1)
        A.tick(at(121))
        A.tick(at(122))
        self.assertEqual(list(box.iterdir()), [])
        self.assertEqual(sum("Runs out soon" in str(x) and "a yes" in str(x) for x in self.home_queue()), 1)
        A.close(1, "Asha (main)")
        n = len(self.home_queue())
        A.tick(at(300))
        self.assertEqual(len(self.home_queue()), n)

    def test_home_hears_that_it_runs_out(self):
        A.said(self.key, "NEEDS: the owner | a yes | 10:30", T0)
        A.tick(at(1))
        self.assertIn("Runs out soon", self.home_queue()[0])

    def test_until(self):
        for text, want in (("18:00", "2030-01-02T18:00"), ("07:00", "2030-01-03T07:00"),
                           ("tomorrow 9:30", "2030-01-03T09:30"), ("24 Dec 07:00", "2030-12-24T07:00"),
                           ("2030-02-01 08:15", "2030-02-01T08:15"), ("Friday", "2030-01-04T18:00"),
                           ("tonight", "2030-01-02T22:00"), ("now", "2030-01-02T11:00"), ("-", ""), ("", "")):
            self.assertEqual(A.until_time(text, T0)[:16], want, text)

    def test_the_side_panel_and_the_command_show_it(self):
        A.said(self.key, "NEEDS: Asha | the final link | 18:00", T0)
        self.assertEqual(HP._asked(A.open_needs()[0], T0)["text"].split(" (by")[0], "Asha: The final link")
        self.assertIn("the final link", self.ak("home", "needs")[1])
        rc, out, err = self.ak("home", "needs", "close", "1")
        self.assertEqual(rc, 0, err)
        self.assertEqual(A.open_needs(), [])


class HookTest(AsksBase):
    def run_hook(self, role: str, payload: str, **env) -> subprocess.CompletedProcess:
        cmd = json.loads(G.launch_settings())["hooks"]["Stop"][0]["hooks"][0]["command"]
        e = {k: v for k, v in os.environ.items() if not k.startswith("AGENTRYKIT_TICKET")}
        return subprocess.run(["sh", "-c", cmd], input=payload, text=True, capture_output=True, timeout=30,
                              env={**e, "AGENTRYKIT_ROLE": role, "AGENTRYKIT_ROOT": str(self.root), **env})

    def payload(self) -> str:
        n = self.ask()
        self.prompt(f"[Asha (main)] #{n} is it live?")
        self.reply("It is live.")
        return json.dumps({"transcript_path": str(self.f), "last_assistant_message": "It is live."})

    def test_the_command_claude_code_runs_sends_the_forgotten_answer(self):
        r = self.run_hook("assistant", self.payload())
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))
        self.assertIn("It is live.", self.home_queue()[0])

    def test_a_worker_and_home_itself_are_left_alone(self):
        p = self.payload()
        for role in ("developer", "main", ""):
            self.assertEqual(self.run_hook(role, p).returncode, 0)
        self.run_hook("lead", p, AGENTRYKIT_TICKET="T-1")
        self.assertEqual(self.home_queue(), [])

    def test_it_never_fails_the_chat(self):
        self.assertEqual(self.run_hook("assistant", "not json").returncode, 0)

    def test_the_ticker_finds_what_a_chat_without_the_hook_forgot(self):
        self.payload()
        from agentrykit import share
        state = B.kit_state_dir(self.root)
        cf = share.chat_file(state, "assistant")
        cf.parent.mkdir(parents=True, exist_ok=True)
        cf.write_text("x")
        os.utime(self.f, (at(1).timestamp(),) * 2)
        with mock.patch.object(share, "transcript", return_value=self.f):
            self.assertEqual(len(A.scan(at(2))), 1)
            self.assertEqual(A.scan(at(3)), [])
        self.assertIn("It is live.", self.home_queue()[0])


class HomeChatTest(AsksBase):
    def test_a_moved_session_id_is_followed(self):
        from agentrykit import chatpane as CP
        from agentrykit import share
        home, acct = PJ.home_dir(), self.d / "claude-home"
        share.chat_id(home, "main")
        share.new_chat(home, "main", "old-id")
        (acct / "sessions").mkdir(parents=True)
        (acct / "sessions" / "77.json").write_text(json.dumps({"pid": 77, "sessionId": "new-id"}))
        pane = {"pane": "%1", "pid": "77", "dead": False, "cmd": ""}
        self.assertEqual(CP.follow_home(pane), "")            # no transcript of that id: keep the old one
        f = share.transcript(acct, home, "new-id")
        f.parent.mkdir(parents=True)
        f.write_text("{}\n")
        self.assertEqual(CP.follow_home(pane), "new-id")
        self.assertEqual(share.chat_id(home, "main"), "new-id")
        self.assertEqual((CP.follow_home(pane), CP.follow_home(None)), ("", ""))

    def test_homes_script_without_the_variables_still_signs_as_home(self):
        with mock.patch.object(owner, "chat_role", return_value="chat"), \
             mock.patch.object(owner, "kit_role_above", return_value="main"):
            self.assertEqual(PJ.signer(), PJ.main_name())


if __name__ == "__main__":
    import unittest
    unittest.main()
