"""What the kit writes into the owner's Slack by itself: two plain sentences, nothing of the kit's inner life."""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_registry import Base  # noqa: E402

from agentrykit import home_tick as HT  # noqa: E402
from agentrykit import ownernote as ON  # noqa: E402

T0 = 1_800_000_000


class Fit(unittest.TestCase):
    def test_what_is_refused(self):
        for bad in ("", "One. Two. Three.", "Look at it.\nPlease.", "x" * 241, "T-12 waits for you.", "Answer #12 please.",
                    "See ~/notes/today.md please.", "Run `ls` please.", "Say ak home needs close 3.", "Look at pane 7."):
            self.assertTrue(ON.problem(bad), bad)

    def test_what_goes(self):
        for ok in ("Please type /login in one of the chats.", "Version 2.3.4 waits. Please answer by 18:00."):
            self.assertEqual(ON.problem(ok), "", ok)

    def test_every_text_about_home_is_fit(self):
        ask = "Which port?\n❯ 1. Keep it\n  2. Move it\nEnter to confirm · Esc to cancel\n"
        draft = "\n" + "─" * 40 + "\n> half a thought\n" + "─" * 40 + "\n"
        for why, screen, word in (("", ask, "question"), ("an unsent draft is on its input line", draft, "never sent"),
                                  ("the pane is in copy-mode (scrolled back)", "", "press q"), ("", "", "look at")):
            text = HT._home_owner_text("Asha", why, screen)
            self.assertIn(word, text)
            self.assertIn("lease ", text)
            self.assertEqual(ON.problem(text), "")
            self.assertNotIn("half a thought", text)
            self.assertNotIn("Which port", text)
        self.assertEqual(HT._home_owner_text("Asha", "the owner used this pane 3 s ago (waits for 20 s of quiet)", ""), "")


class Send(Base):
    def test_one_file_per_note_and_none_for_an_unfit_text(self):
        from agentrykit import projects as PJ
        self.assertIn("no slack-outbox", ON.send("login", "Please sign in.", T0))
        box = PJ.home_dir() / "slack-outbox"
        box.mkdir(parents=True)
        self.assertEqual(ON.send("login", "Please sign in.", T0), "")
        self.assertEqual(ON.send("login", "Please sign in again.", T0), "")      # same second: nothing overwritten
        self.assertIn("not fit", ON.send("login", "T-9 is held.", T0))
        notes = [json.loads(f.read_text()) for f in sorted(box.iterdir())]
        self.assertEqual(sorted(n["text"] for n in notes), ["Please sign in again.", "Please sign in."])
        self.assertEqual({n["kind"] for n in notes}, {"owner_note"})
        self.assertEqual(next(box.iterdir()).stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
