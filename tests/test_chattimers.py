"""A closed chat's own timers and reminders start it again."""
import datetime as _dt
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_home_tick as THT  # noqa: E402

from agentrykit import board as B  # noqa: E402
from agentrykit import chattimers as CT  # noqa: E402
from agentrykit import home_tick as HT  # noqa: E402
from agentrykit import projects as PJ  # noqa: E402
from agentrykit import registry as R  # noqa: E402
from agentrykit import share  # noqa: E402
from agentrykit import up as UP  # noqa: E402
from agentrykit import watcher as W  # noqa: E402

at = THT.at


def ms(t: _dt.datetime) -> float:
    return t.timestamp() * 1000 + 0.25


def made(tid: str, due: _dt.datetime, prompt: str = "look again", cron: str = "", when: _dt.datetime = at(0)) -> list[dict]:
    """What Claude Code writes for one created timer: the request, then its result."""
    ask = {"cron": cron or "1 2 3 4 *", "recurring": bool(cron), "prompt": prompt}
    return [{"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "u" + tid, "name": "CronCreate", "input": ask}]}},
            {"type": "user", "timestamp": when.isoformat().replace("+00:00", "Z"),
             "message": {"content": [{"type": "tool_result", "tool_use_id": "u" + tid, "content": f"Scheduled {tid}"}]},
             "toolUseResult": {"id": tid, "humanSchedule": "in words", "recurring": bool(cron), "nextFireAt": ms(due)}}]


def cancelled(tid: str) -> dict:
    return {"type": "user", "message": {"content": [{"type": "tool_result", "content": f"Cancelled job {tid}."}]},
            "toolUseResult": {"id": tid}}


def loop(due: float) -> dict:
    return {"type": "user", "message": {"content": []}, "toolUseResult": {"scheduledFor": due}}


def carried(*tasks: dict) -> dict:
    """What Claude Code writes after a compaction or into a new session: the timers it takes along."""
    return {"type": "attachment", "attachment": {"type": "session_cron_carry", "tasks": list(tasks)}}


def task(tid: str, cron: str, born: _dt.datetime, recurring: bool = True, **kw) -> dict:
    return {"id": tid, "cron": cron, "prompt": "look again", "createdAt": int(ms(born)), "recurring": recurring, **kw}


DIALOG = "\x1b[1mBackground work is running\x1b[0m\n  scheduled task  \x1b[2m%s\x1b[0m  (look again ...)\n\n❯ 1. Exit and stop tasks\n  2. Stay\n"


def write(f: Path, rows: list[dict]) -> Path:
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("not json \"nextFireAt\"\n" + "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows))
    return f


class PendingTest(unittest.TestCase):
    def setUp(self):
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.f = Path(tmp.name) / "t.jsonl"

    def ids(self, rows, since) -> list[str]:
        return [t["id"] for t in CT.pending(write(self.f, rows), since)]

    def test_what_is_still_to_come_soonest_first(self):
        rows = made("late", at(90)) + made("soon", at(30), "read the log") + made("gone", at(5)) + made("off", at(40)) + [cancelled("off")]
        self.assertEqual(self.ids(rows, at(10)), ["soon", "late"])
        self.assertEqual(CT.pending(self.f, at(10))[0]["prompt"], "read the log")
        self.assertEqual(self.ids([], at(0)), [])
        self.assertEqual(CT.pending(self.f.with_name("none"), at(0)), [])

    def test_a_loops_newest_pass_counts_and_an_ended_loop_has_none(self):
        self.assertEqual(self.ids([loop(ms(at(5))), loop(ms(at(50)))], at(10)), ["loop"])
        self.assertEqual(self.ids([loop(ms(at(50))), loop(0)], at(10)), [])

    def test_a_recurring_timer_comes_again_until_it_expires(self):
        rows = made("hourly", at(5), cron="7 * * * *")
        due = _dt.datetime.fromisoformat(CT.pending(write(self.f, rows), at(300))[0]["due"])
        self.assertEqual(due.minute, 7)
        self.assertTrue(at(300) < due <= at(360))
        self.assertEqual(self.ids(rows, at(31 * 24 * 60)), [])

    def test_a_timer_taken_along_from_an_older_session_counts(self):
        rows = [carried(task("c65c", "33 9,19 * * *", at(-3000)), task("once", at(40).astimezone().strftime("%M %H %d %m *"), at(-10), False))]
        got = {t["id"]: t for t in CT.pending(write(self.f, rows), at(10))}
        self.assertEqual(set(got), {"c65c", "once"})
        self.assertEqual(_dt.datetime.fromisoformat(got["c65c"]["due"]).minute, 33)
        self.assertEqual(got["c65c"]["cron"], "33 9,19 * * *")
        self.assertEqual(self.ids(rows + [cancelled("c65c")], at(10)), ["once"])
        self.assertEqual(self.ids(rows, at(50)), ["c65c"])
        self.assertEqual(self.ids(rows, at(31 * 24 * 60)), [], "both are over after 30 days")

    def test_the_chats_own_list_is_the_truth_at_that_moment(self):
        jobs = {"type": "user", "message": {"content": []}, "toolUseResult": {"jobs": [
            {"id": "new", "cron": "1 2 3 4 *", "prompt": "p", "recurring": False, "nextFireAt": ms(at(70))}]}}
        self.assertEqual(self.ids(made("gone", at(60)) + [loop(ms(at(50))), jobs], at(10)), ["loop", "new"])

    def test_a_timer_without_a_time_is_named(self):
        lost = []
        self.assertEqual(CT.pending(write(self.f, [carried(task("odd", "every day", at(0)))]), at(10), lost), [])
        self.assertEqual(lost, ["timer odd (every day)"])
        lost.clear()
        CT.pending(write(self.f, made("old", at(5), cron="7 * * * *")), at(31 * 24 * 60), lost)
        self.assertEqual(lost, [], "one that has expired is not lost")

    def test_the_exit_dialogs_timers_are_compared_with_the_known_ones(self):
        known = [{"id": "a", "cron": "33 9,19 * * *"}]
        self.assertEqual(HT._unknown_timers(DIALOG % "33 9,19 * * *", known), [])
        self.assertEqual(HT._unknown_timers(DIALOG % "33 9,19 * * *", []), ["timer 33 9,19 * * *"])
        self.assertEqual(HT._unknown_timers("33 9,19 * * *", []), [], "no exit dialog")

    def test_cron_lines(self):
        t = _dt.datetime(2026, 11, 11, 20, 0).astimezone()        # a Wednesday
        for cron, want in (("30 9 * * 1-5", "11-12 09:30"), ("*/20 20 * * *", "11-11 20:20"), ("0 8 1 12 *", "12-01 08:00"),
                           ("5 8 * * 0", "11-15 08:05"), ("5 8 * * 7", "11-15 08:05"), ("0 8 20 * 5", "11-13 08:00")):
            self.assertEqual(CT.next_fire(cron, t).strftime("%m-%d %H:%M"), want, cron)
        for bad in ("", "x * * * *", "0 0 31 2 *"):
            self.assertIsNone(CT.next_fire(bad, t), bad)


class TickTest(THT.TwoProjectTickTest):
    """The real pass, with a chat that set itself a timer. (The inherited tests run in test_home_tick.)"""

    def setUp(self):
        super().setUp()
        self.state = B.kit_state_dir(self.roots["beta"])

    def transcript(self, rows: list[dict], alive: _dt.datetime) -> None:
        sid = share.chat_id(self.state, "assistant")
        f = write(share.transcript(Path(os.environ["CLAUDE_CONFIG_DIR"]), self.roots["beta"], sid), rows)
        os.utime(f, (alive.timestamp(),) * 2)

    def open_then_close(self, rows, alive=at(0)) -> None:
        with mock.patch.object(W, "lead_pane", return_value=None):
            PJ.say("beta", None, "hello")
        HT.tick(at(0))
        HT.tick(at(0, 40))
        self.transcript(rows, alive)
        HT.tick(at(1))
        did = HT.tick(at(22)) + HT.tick(at(23))
        self.assertTrue(any("beta: closed" in d for d in did), did)

    def test_its_own_timer_starts_a_chat_closed_for_being_idle(self):
        self.open_then_close(made("aa11", at(60), "read the night's log"))
        self.assertEqual([d for d in HT.tick(at(59)) if "beta" in d], [])
        did = HT.tick(at(60, 30))
        self.assertTrue(any("own timer aa11 is due" in d for d in did), did)
        self.assertTrue(any("start beta's Assistant (1 message" in d for d in did), did)
        HT.tick(at(61, 30))
        typed = [t for t in self.typed(self.sess("beta")) if "aa11" in t]
        self.assertEqual(len(typed), 1, typed)
        self.assertTrue(typed[0].startswith("[your own timer] aa11, due ") and typed[0].endswith("read the night's log"), typed)

    def test_its_own_timer_starts_the_chat_of_a_paused_project_but_not_of_a_stopped_one(self):
        self.open_then_close(made("aa11", at(60), "read the night's log"))
        HT.tick(at(59))
        R.set_paused("beta", True, stopped=True)
        did = HT.tick(at(60, 30))
        self.assertTrue(any("own timer aa11 is due" in d for d in did), did)
        self.assertFalse(any("start beta's" in d for d in did), did)
        R.set_paused("beta", True)
        did = HT.tick(at(61, 30))
        self.assertTrue(any("start beta's Assistant (1 message" in d for d in did), did)
        self.assertTrue(R.resolve("beta").paused, "the pause itself stays")

    def test_a_timer_due_soon_keeps_the_chat_open(self):
        with mock.patch.object(W, "lead_pane", return_value=None):
            PJ.say("beta", None, "hello")
        HT.tick(at(0))
        HT.tick(at(0, 40))
        self.transcript(made("aa11", at(30)), at(0))
        HT.tick(at(1))
        self.assertFalse(any("sent /exit" in d for d in HT.tick(at(22))))
        self.assertTrue(any("sent /exit" in d for d in HT.tick(at(31))), "it is over: the chat closes")

    def ready(self, rows) -> None:
        with mock.patch.object(W, "lead_pane", return_value=None):
            PJ.say("beta", None, "hello")
        HT.tick(at(0))
        HT.tick(at(0, 40))
        self.transcript(rows, at(0))
        HT.tick(at(1))

    def test_a_timer_from_an_older_session_is_kept_through_the_close(self):
        self.open_then_close([carried(task("c65c", at(60).astimezone().strftime("%M %H * * *"), at(-3000)))])
        HT.tick(at(24))
        key = PJ.R.resolve("beta").key
        self.assertEqual([t["id"] for t in HT._load_state()["projects"][key]["timers"]], ["c65c"])

    def test_a_timer_that_cannot_be_kept_keeps_the_chat_open_and_home_hears_it_once(self):
        self.ready([carried(task("odd", "every day", at(0)))])
        from agentrykit import home as H
        with mock.patch.object(H, "say", return_value="queued") as say:
            did = HT.tick(at(22)) + HT.tick(at(23))
        self.assertFalse([d for d in did if "beta" in d and ("/exit" in d or "closed" in d)], did)
        said = [c.args[0] for c in say.call_args_list if "beta" in c.args[0]]
        self.assertEqual(len(said), 1, said)
        self.assertIn("timer odd (every day)", said[0])

    def test_an_unknown_timer_in_the_exit_dialog_stops_the_close(self):
        self.ready([])
        from agentrykit import home as H
        from agentrykit import stallguard as SG
        real = HT.snapshot

        def stays(p):           # the fake chat ends at /exit; a real one waits in its dialog
            s = real(p)
            return {**s, "top_pane": s["top_pane"] or "%99"} if s["name"] == "beta" else s

        with mock.patch.object(H, "say", return_value="queued") as say:
            self.assertTrue(any("beta" in d and "sent /exit" in d for d in HT.tick(at(22))))
            with mock.patch.object(HT, "_screen", return_value=DIALOG % "33 9,19 * * *"), mock.patch.object(SG, "tick", return_value=[]), \
                    mock.patch.object(HT, "snapshot", side_effect=stays):
                did = HT.tick(at(23)) + HT.tick(at(24))
        self.assertFalse([d for d in did if "beta: closed" in d], did)
        said = [c.args[0] for c in say.call_args_list if "beta" in c.args[0]]
        self.assertEqual(len(said), 1, said)
        self.assertIn("33 9,19 * * *", said[0])

    def test_the_stall_check_knows_which_chat_the_kit_is_closing(self):
        self.ready([])
        from agentrykit import stallguard as SG
        seen = []
        with mock.patch.object(SG, "tick", side_effect=lambda snaps, now: seen.append({s["name"]: bool(s.get("closing")) for s in snaps}) or []):
            HT.tick(at(21))
            HT.tick(at(21, 5))
            HT.tick(at(23))
        self.assertEqual([x["beta"] for x in seen], [True, True, False], seen)

    def test_closed_with_ak_down_too_but_a_first_look_starts_nothing_old(self):
        (self.state / "chats").mkdir(parents=True, exist_ok=True)
        UP._closed_file(self.state).write_text(at(0).isoformat())
        self.transcript(made("old", at(-60)) + made("aa11", at(60)), at(-90))
        self.assertEqual([d for d in HT.tick(at(1)) if "beta" in d], [])
        self.assertTrue(any("own timer aa11 is due" in d for d in HT.tick(at(61))))

    def test_a_reminder_from_a_script_starts_it_and_a_note_does_not(self):
        with mock.patch.object(W, "lead_pane", return_value=None):
            PJ.say("beta", None, "for your information", fyi=True)
            self.assertEqual([d for d in HT.tick(at(1)) if "start beta" in d], [])
            PJ.say("beta", None, "the night run is over", reminder=True)
        m = PJ.outbox(PJ.R.resolve("beta").key)["assistant"][-1]
        self.assertEqual((m["by"], "fyi" in m, m["text"]), ("your own reminder", False, "the night run is over"))
        self.assertTrue(any("start beta's Assistant (1 message" in d for d in HT.tick(at(2))))


for _n in [n for n in dir(THT.TwoProjectTickTest) if n.startswith("test_")]:
    setattr(TickTest, _n, None)

if __name__ == "__main__":
    unittest.main()
