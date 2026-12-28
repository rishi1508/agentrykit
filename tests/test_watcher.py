"""The one watcher: what wakes the lead, batching, quiet hours, delivery, and the pid-locked process."""
from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from c_helpers import TempRepo  # noqa: E402

from agentrykit import board as B  # noqa: E402
from agentrykit import watcher as W  # noqa: E402
from agentrykit._ccommon import load_config, log_event  # noqa: E402

UTC = dt.timezone.utc


def parse(ts):
    return dt.datetime.fromisoformat(ts)
T0 = dt.datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
NO_QUIET = '[schedule]\nquiet_hours = ""\n'


# chat screens as `tmux capture-pane -e` returns them (Claude Code 2.x; BOXED is the older bordered input)
_RULE = "\x1b[38;5;244m" + "\u2500" * 60
_FOOT = "\x1b[39m  \x1b[38;5;211m\u23f5\u23f5 bypass permissions on\x1b[38;5;246m (shift+tab to cycle)\x1b[39m\n"
IDLE = f"\u23fa Done.\n\n{_RULE}\n\x1b[39m\u276f\xa0\n{_RULE}\n{_FOOT}"
SUGGESTION = f"\u23fa Done.\n\n{_RULE}\n\x1b[39m\u276f\xa0\x1b[7mp\x1b[27m\x1b[2mrogress %?\x1b[0m\n{_RULE}\n{_FOOT}"
DRAFT = f"\u23fa Done.\n\n{_RULE}\n\x1b[39m\u276f\xa0tell me about T-1\n{_RULE}\n{_FOOT}"
BUSY = ("\x1b[38;5;174m\u2736\x1b[39m \x1b[38;5;174mSublimating\u2026 \x1b[38;5;246m(2m 16s \u00b7 \u2193\x1b[39m "
        "\x1b[38;5;246m9.7k tokens)\x1b[39m\n\n" + f"{_RULE}\n\x1b[38;5;246m\u276f\xa0\x1b[39m\n{_RULE}\n"
        "\x1b[39m  \u23f5\u23f5 bypass permissions on (shift+tab to cycle) \u00b7 esc to in\u2026\x1b[39m\n")
BOXED = "\u256d" + "\u2500" * 30 + "\u256e\n\u2502 > " + " " * 27 + "\u2502\n\u2570" + "\u2500" * 30 + "\u256f\n  ? for shortcuts\n"



def idle(draft: str) -> str:
    """IDLE with `draft` typed on its input line (what a chat draws as keys arrive)."""
    return f"\u23fa Done.\n\n{_RULE}\n\x1b[39m\u276f\xa0{draft}\n{_RULE}\n{_FOOT}"


def suggestion(draft: str) -> str:
    return idle(draft) if draft else SUGGESTION


def busy(draft: str) -> str:
    return BUSY.replace("\u276f\xa0\x1b[39m", f"\u276f\xa0\x1b[39m{draft}")


def boxed(draft: str) -> str:
    return BOXED.replace("> " + " " * 27, "> " + draft.ljust(27))


class _Keys(list):
    """The keys a stub tmux was sent, plus its state (`st`) and the verbs it was asked (`calls`)."""

def tk(tid, status, updated=T0, notes=()):
    return {"id": tid, "status": status, "updated": updated.isoformat(), "notes": [{"text": n} for n in notes]}


class Base(unittest.TestCase):
    config = NO_QUIET

    def setUp(self):
        self.r = TempRepo(self.config)
        self.root = self.r.root
        self.cfg = load_config(self.root)
        self.cfg.setdefault("lead", {})["notify"] = "outbox"   # never type into a real tmux pane

    def tearDown(self):
        self.r.cleanup()

    def once(self, at, tickets=(), **kw):
        kw.setdefault("slots_st", {})
        kw.setdefault("mem_gb", None)
        kw.setdefault("spend_usd", None)
        kw.setdefault("daily_line", None)
        return W.run_once(self.root, self.cfg, at=at, tickets=list(tickets), **kw)

    def outbox(self) -> str:
        f = W.watch_dir(self.root) / "outbox.md"
        return f.read_text() if f.exists() else ""


class TestActionable(Base):
    def test_first_tick_is_a_baseline_not_news(self):
        self.assertIsNone(self.once(T0, [tk("T-1", "blocked"), tk("T-2", "review")]))

    def test_blocked_and_review_wake_the_lead_once(self):
        self.once(T0, [tk("T-1", "in-progress"), tk("T-2", "in-progress")])
        t1 = T0 + dt.timedelta(minutes=1)
        msg = self.once(t1, [tk("T-1", "blocked", t1, ["claimed by x", "which DB? my default: sqlite"]),
                             tk("T-2", "review", t1)])
        self.assertIn("T-1 blocked: which DB? my default: sqlite", msg)
        self.assertIn("T-2 ready for review", msg)
        self.assertIn("2 things need you", msg)
        self.assertIn("T-1 blocked", self.outbox())
        # nothing changed: silence, even after the window
        self.assertIsNone(self.once(T0 + dt.timedelta(hours=1), [tk("T-1", "blocked", t1), tk("T-2", "review", t1)]))

    def test_claims_notes_and_merges_are_not_news(self):
        self.once(T0, [tk("T-1", "new")])
        log_event(self.root, "merged", tickets=["T-9"], head="abc")
        log_event(self.root, "wt_new", ticket="T-1", path="/x")
        self.assertIsNone(self.once(T0 + dt.timedelta(minutes=30), [tk("T-1", "in-progress", T0 + dt.timedelta(minutes=29))]))

    def test_stalled_in_progress_ticket(self):
        self.cfg.setdefault("watch", {})["stalled_minutes"] = 30
        self.once(T0, [tk("T-1", "in-progress", T0)])
        msg = self.once(T0 + dt.timedelta(minutes=45), [tk("T-1", "in-progress", T0)])
        self.assertIn("T-1 silent 45m", msg)

    def test_no_silent_line_while_the_login_is_out(self):
        from agentrykit import loginguard as LG
        self.cfg.setdefault("watch", {})["stalled_minutes"] = 30
        self.once(T0, [tk("T-1", "in-progress", T0)])
        with mock.patch.object(LG, "quiet", return_value=True):
            self.assertIsNone(self.once(T0 + dt.timedelta(minutes=45), [tk("T-1", "in-progress", T0)]))
        self.assertIn("T-1 silent 75m", self.once(T0 + dt.timedelta(minutes=75), [tk("T-1", "in-progress", T0)]))

    def test_gate_red_needs_a_streak_and_a_merge_resets_it(self):
        self.once(T0)
        log_event(self.root, "gate_failed", tickets=["T-1"], rc=1)
        self.assertIsNone(self.once(T0 + dt.timedelta(minutes=1)))
        log_event(self.root, "gate.end", ok=False, tickets=["T-2"])   # this name counts too
        self.assertIn("gate red 2x in a row (last: T-2)", self.once(T0 + dt.timedelta(minutes=20)))
        log_event(self.root, "merge", tickets=["T-3"], sha="abc")
        log_event(self.root, "gate_failed", tickets=["T-4"], rc=1)
        self.assertIsNone(self.once(T0 + dt.timedelta(minutes=40)))

    def test_conflict_and_slot_timeout(self):
        self.once(T0)
        log_event(self.root, "conflict", ticket="T-5")
        log_event(self.root, "slot_timeout", slot_kind="gate", slot=0, label="npm test")
        msg = self.once(T0 + dt.timedelta(minutes=1))
        self.assertIn("T-5 conflicts with main", msg)
        self.assertIn("gate slot timed out: npm test", msg)

    def test_no_merge_while_review_waits(self):
        self.cfg.setdefault("watch", {})["no_merge_hours"] = 2
        self.once(T0, [tk("T-1", "review")])
        self.assertIsNone(self.once(T0 + dt.timedelta(hours=1), [tk("T-1", "review")]))
        self.assertIn("no merge for 2h; 1 in review (T-1)", self.once(T0 + dt.timedelta(hours=3), [tk("T-1", "review")]))

    def test_slot_held_too_long_and_long_queue(self):
        self.cfg.setdefault("limits", {})["heavy_max_hold_min"] = 10
        self.once(T0)
        slots = {"heavy": {"holders": [{"pid": 42, "since": "x", "held_sec": 20 * 60}],
                           "waiting": [{"waited_sec": 31 * 60}]}}
        msg = self.once(T0 + dt.timedelta(minutes=1), slots_st=slots)
        self.assertIn("heavy slot stuck 20m (pid 42)", msg)
        self.assertIn("1 waiting >30m for the heavy slot", msg)

    def _gate(self, pid, held_min=93):
        self.cfg.setdefault("limits", {})["gate_max_hold_min"] = 90
        return {"gate": {"holders": [{"pid": pid, "slot": 0, "label": "merge T-322", "held_sec": held_min * 60,
                                      "since_epoch": time.time() - held_min * 60}], "waiting": []}}

    def test_train_gate_whose_log_grows_is_not_stuck(self):
        """An ak merge held gate slot 0 for a train; its
        gate-train-*.log kept growing, yet the watcher typed "gate slot stuck 92m": it judged by slot age alone."""
        lone = subprocess.Popen(["sleep", "30"])          # the merge itself, between gate runs: no test children
        self.addCleanup(lambda: lone.kill() or lone.wait())
        logs = W.state_dir(self.root) / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        log = logs / "gate-train-T-312-T-321-20261211-115508.log"
        log.write_text("tests/portal ........ [ 48%]\n")
        self.once(T0)
        self.assertIsNone(self.once(T0 + dt.timedelta(minutes=1), slots_st=self._gate(lone.pid)))
        # the same holder whose log went quiet past watchdogs.idle_hold_min is stuck
        os.utime(log, (time.time() - 50 * 60, time.time() - 50 * 60))
        self.assertIn(f"gate slot stuck 93m (pid {lone.pid})",
                      self.once(T0 + dt.timedelta(minutes=20), slots_st=self._gate(lone.pid)))

    def test_gate_whose_tests_use_cpu_is_not_stuck_a_hung_one_is(self):
        """No log growth (output buffered until the end), but the gate's process tree keeps using CPU: working.
        A tree that is alive but uses no CPU and writes nothing is hung."""
        spin = subprocess.Popen(["sh", "-c", "while :; do :; done & wait"], start_new_session=True)
        hung = subprocess.Popen(["sh", "-c", "sleep 60; :"], start_new_session=True)
        self.addCleanup(lambda: [os.killpg(p.pid, 9) or p.wait() for p in (spin, hung)])
        time.sleep(0.3)
        self.once(T0)
        self.assertIsNone(self.once(T0 + dt.timedelta(minutes=1), slots_st=self._gate(spin.pid)))
        time.sleep(0.3)
        self.assertIsNone(self.once(T0 + dt.timedelta(minutes=20), slots_st=self._gate(spin.pid)))
        self.assertIsNone(self.once(T0 + dt.timedelta(minutes=40), slots_st=self._gate(hung.pid)))  # first look
        time.sleep(0.3)
        self.assertIn(f"gate slot stuck 93m (pid {hung.pid})",
                      self.once(T0 + dt.timedelta(minutes=60), slots_st=self._gate(hung.pid)))

    def test_budget_and_daily_line_once_a_day(self):
        self.cfg.setdefault("budget", {}).update({"daily_usd": 10, "pace_target_pct": 80})
        self.once(T0)
        msg = self.once(T0 + dt.timedelta(minutes=20), spend_usd=8.5, daily_line="yesterday: $4.10 per merge")
        self.assertIn("past 80% of $10", msg)
        self.assertIn("$4.10 per merge", msg)
        self.assertIsNone(self.once(T0 + dt.timedelta(minutes=40), spend_usd=9.0, daily_line="again"))


class TestBatching(Base):
    def test_digest_window_batches_then_flushes(self):
        self.once(T0, [tk("T-1", "new"), tk("T-2", "new")])
        self.assertIn("T-1", self.once(T0 + dt.timedelta(minutes=1), [tk("T-1", "review"), tk("T-2", "new")]))
        # inside the 15 min window: held
        self.assertIsNone(self.once(T0 + dt.timedelta(minutes=5), [tk("T-1", "review"), tk("T-2", "review")]))
        st = json.loads((W.watch_dir(self.root) / "state.json").read_text())
        t2 = B.shown("T-2", B.key_of(self.root))
        self.assertEqual([p["text"] for p in st["pending"]], [f"{t2} ready for review"])
        self.assertIn(f"{t2} ready for review", self.once(T0 + dt.timedelta(minutes=17), [tk("T-1", "review"), tk("T-2", "review")]))

    def test_memory_is_urgent_and_skips_the_window(self):
        self.cfg.setdefault("limits", {})["mem_floor_gb"] = 8
        self.once(T0, [tk("T-1", "new")])
        self.once(T0 + dt.timedelta(minutes=1), [tk("T-1", "review")])
        msg = self.once(T0 + dt.timedelta(minutes=2), [tk("T-1", "review")], mem_gb=3.0)
        self.assertIn("free memory 3.0 GB", msg)
        self.assertIsNone(self.once(T0 + dt.timedelta(minutes=3), [tk("T-1", "review")], mem_gb=6.0))  # above floor/2

    def test_at_most_ten_lines(self):
        self.once(T0, [tk(f"T-{i}", "new") for i in range(14)])
        msg = self.once(T0 + dt.timedelta(minutes=1), [tk(f"T-{i}", "review") for i in range(14)])
        self.assertEqual(msg.count("\n- "), 11)
        self.assertIn("and 4 more", msg)

    def test_dry_run_changes_nothing(self):
        self.once(T0, [tk("T-1", "new")])
        before = (W.watch_dir(self.root) / "state.json").read_text()
        msg = self.once(T0 + dt.timedelta(minutes=1), [tk("T-1", "blocked")], dry_run=True)
        self.assertIn("T-1 blocked", msg)
        self.assertEqual(before, (W.watch_dir(self.root) / "state.json").read_text())
        self.assertEqual(self.outbox(), "")


class TestStaleAndRepeats(Base):
    """A waiting notice older than 12 h is dropped; repeats from one watchdog are one line with a count."""

    @staticmethod
    def p(text, at, **kw):
        return {"text": text, "urgent": False, "at": at.isoformat(), **kw}

    def chan(self, who, body):
        return f"channel @all from {who}: {body} \u2192 ak channel read"

    def test_notices_older_than_twelve_hours_are_dropped(self):
        old, new = T0 - dt.timedelta(hours=13), T0 - dt.timedelta(hours=11)
        out = W.squash([self.p("old news", old), self.p("fresh news", new)], T0)
        self.assertEqual([x["text"] for x in out], ["fresh news"])

    def test_repeats_collapse_to_one_line_with_count_and_the_latest_value(self):
        ps = [self.p(self.chan("memguard", f"**DISK GUARD: only {gb} GB free on /**"), T0 - dt.timedelta(minutes=30 - i))
              for i, gb in enumerate([12, 11, 10, 9, 7])]
        out = W.squash(ps, T0)
        self.assertEqual(len(out), 1)
        self.assertIn("only 7 GB free", W.render(out[0]))
        self.assertIn("x5", W.render(out[0]))

    def test_a_newer_post_of_the_same_watchdog_supersedes_the_older_status(self):
        ps = [self.p(self.chan("memguard", "**DISK GUARD: CRITICAL, only 5 GB free**"), T0 - dt.timedelta(minutes=20)),
              self.p(self.chan("memguard", "**DISK GUARD: back to normal** (20 GB free)"), T0 - dt.timedelta(minutes=5))]
        out = W.squash(ps, T0)
        self.assertEqual(len(out), 1)
        self.assertIn("back to normal", out[0]["text"])

    def test_other_senders_and_other_labels_stay_apart(self):
        ps = [self.p(self.chan("memguard", "**DISK GUARD: only 7 GB**"), T0),
              self.p(self.chan("memguard", "**MEMORY GUARD: only 3 GB**"), T0),
              self.p(self.chan("chats", "Lead chat restarted (1)"), T0),
              self.p(self.chan("other", "**DISK GUARD: only 7 GB**"), T0)]
        self.assertEqual(len(W.squash(ps, T0)), 4)

    def test_same_first_sixty_chars_collapse_and_nomerge_is_one(self):
        a = "Lead chat restarted after the pane died, again and again, number "
        out = W.squash([self.p(self.chan("chats", a + "1"), T0 - dt.timedelta(minutes=9)),
                        self.p(self.chan("chats", a + "2"), T0)], T0)
        self.assertEqual(len(out), 1)
        self.assertTrue(out[0]["text"].endswith("2 \u2192 ak channel read"))
        out = W.squash([self.p("no merge for 6h; 2 in review (T-1, T-2)", T0 - dt.timedelta(hours=2)),
                        self.p("no merge for 6h; 3 in review (T-1, T-2, T-3)", T0)], T0)
        self.assertEqual([x["text"] for x in out], ["no merge for 6h; 3 in review (T-1, T-2, T-3)"])

    def test_counts_survive_the_next_squash_and_urgency_is_kept(self):
        a = self.p(self.chan("memguard", "**DISK GUARD: only 9 GB**"), T0 - dt.timedelta(minutes=9), urgent=True)
        b = self.p(self.chan("memguard", "**DISK GUARD: only 8 GB**"), T0 - dt.timedelta(minutes=5))
        once = W.squash([a, b], T0)
        twice = W.squash(once + [self.p(self.chan("memguard", "**DISK GUARD: only 7 GB**"), T0)], T0)
        self.assertEqual((twice[0]["n"], twice[0]["urgent"], len(twice)), (3, True, 1))

    def test_a_notice_with_no_stamp_is_kept_and_stamped(self):
        out = W.squash([{"text": "from an older state.json", "urgent": False}], T0)
        self.assertEqual(len(out), 1)
        self.assertEqual(parse(out[0]["at"]), T0)

    def test_run_once_types_one_collapsed_line_and_drops_the_stale_one(self):
        self.once(T0, [tk("T-1", "new")])
        st_path = W.watch_dir(self.root) / "state.json"
        st = json.loads(st_path.read_text())
        st["pending"] = [self.p("an old post", T0 - dt.timedelta(hours=14))] + [
            self.p(self.chan("memguard", f"**DISK GUARD: only {gb} GB free**"), T0 - dt.timedelta(minutes=40 - gb))
            for gb in range(20, 7, -1)]
        st_path.write_text(json.dumps(st))
        msg = self.once(T0 + dt.timedelta(minutes=20), [tk("T-1", "new")])
        self.assertNotIn("an old post", msg)
        self.assertEqual(msg.count("DISK GUARD"), 1)
        self.assertIn("only 8 GB free", msg)
        self.assertIn("(x13", msg)

    def test_queued_messages_collapse_and_old_ones_are_dropped(self):
        a = "[ak] 2 things need you:\n- " + self.chan("memguard", "**DISK GUARD: only 9 GB**")
        b = "[ak] 2 things need you:\n- " + self.chan("memguard", "**DISK GUARD: only 7 GB**")
        merged = W._merge([a, b])
        self.assertEqual(merged.count("DISK GUARD"), 1)
        self.assertIn("only 7 GB", merged)
        q = W._queue_path(self.root)
        q.parent.mkdir(parents=True, exist_ok=True)
        old = (dt.datetime.now(UTC) - dt.timedelta(hours=13)).isoformat()
        q.write_text(json.dumps({"texts": ["- stale thing"], "at": [old]}))
        self.cfg["lead"]["notify"] = "tmux"
        self.cfg["lead"]["tmux_target"] = "nosuch:0"
        with mock.patch.object(W, "type_message", return_value="") as send:
            self.assertEqual(W._try_queue(self.root, self.cfg, "- fresh thing"), "")
        self.assertEqual(send.call_args[0][1], "- fresh thing")


class TestSettledNotices(Base):
    """A board notice ('ready for review', 'silent', 'blocked') whose ticket has since moved on (done,
    closed) is not typed, and `ak watch clear` drops whatever waits."""

    def test_a_notice_whose_ticket_moved_on_is_dropped_at_send_time(self):
        old = T0 - dt.timedelta(hours=4)
        self.once(T0, [tk("T-2", "in-progress"), tk("T-3", "in-progress")])
        t1 = T0 + dt.timedelta(minutes=1)
        self.assertIn("T-2 ready for review", self.once(t1, [tk("T-2", "review", t1), tk("T-3", "in-progress")]))
        t2 = t1 + dt.timedelta(minutes=2)            # inside the digest window: held
        self.assertIsNone(self.once(t2, [tk("T-2", "review", t1), tk("T-3", "review", t2), tk("T-4", "in-progress", old)]))
        st = W._load_state(W.watch_dir(self.root) / "state.json")
        self.assertEqual({p.get("tid"): p.get("status") for p in st["pending"]}, {"T-3": "review", "T-4": "in-progress"})
        # both done (T-4 gone from the board) before the window ends: nothing is typed, nothing waits
        t3 = t1 + dt.timedelta(minutes=20)
        self.assertIsNone(self.once(t3, [tk("T-2", "done", t3), tk("T-3", "done", t3)]))
        st = W._load_state(W.watch_dir(self.root) / "state.json")
        self.assertEqual(st["pending"], [])

    def test_status_hides_notices_of_tickets_that_moved_on(self):
        sp = W.watch_dir(self.root) / "state.json"
        W._save_state(sp, {"board": {"T-3": "done", "T-5": "review"}, "pending": [
            {"text": "T-3 silent 30m", "urgent": False, "at": W.iso(), "tid": "T-3", "status": "in-progress"},
            {"text": "T-5 ready for review", "urgent": False, "at": W.iso(), "tid": "T-5", "status": "review"},
            {"text": "channel @all from x: hi", "urgent": False, "at": W.iso()}]})
        out = W.status_text(self.root)
        self.assertNotIn("T-3 silent", out)
        self.assertIn("T-5 ready for review", out)
        self.assertIn("channel @all from x", out)
        self.assertIn("2 waiting", out)

    def test_settled_dropped_keeps_everything_without_a_board(self):
        ps = [{"text": "a", "tid": "T-1", "status": "review"}, {"text": "b"}]
        self.assertEqual(W.settled_dropped(ps, None), ps)
        self.assertEqual(W.settled_dropped(ps, {}), [{"text": "b"}])
        self.assertEqual(W._ticket_of("stuck:T-9:2026-11-27T07:00:00"), {"tid": "T-9", "status": "in-progress"})
        self.assertEqual(W._ticket_of("chan:12:lead"), {})

    def test_clear_drops_waiting_notices_and_the_queue(self):
        sp = W.watch_dir(self.root) / "state.json"
        W._save_state(sp, {"last_sent": "x", "pending": [{"text": "a", "urgent": False}, {"text": "b", "urgent": True}]})
        W._queue_path(self.root).write_text(json.dumps({"texts": ["held"], "at": [W.iso()]}))
        self.assertEqual(W.clear(self.root), 3)
        st = W._load_state(sp)
        self.assertEqual((st["pending"], st["last_sent"]), ([], "x"))
        self.assertFalse(W._queue_path(self.root).exists())
        self.assertEqual(W.clear(self.root), 0)
        self.assertIn("0 waiting", W.status_text(self.root))


class TestQuietHours(Base):
    config = '[schedule]\nquiet_hours = "22:00-07:00"\ntimezone = "UTC"\n'

    def test_window_wraps_midnight(self):
        self.assertTrue(W.in_quiet_hours(self.cfg, T0.replace(hour=23)))
        self.assertTrue(W.in_quiet_hours(self.cfg, T0.replace(hour=6, minute=59)))
        self.assertFalse(W.in_quiet_hours(self.cfg, T0.replace(hour=7)))
        self.assertFalse(W.in_quiet_hours({"schedule": {"quiet_hours": ""}}, T0.replace(hour=23)))

    def test_owner_channel_at_night_only_urgent_goes_out_the_rest_waits(self):
        self.cfg["lead"]["notify"] = "command"     # the owner's own channel: quiet hours hold it
        self.cfg.setdefault("limits", {})["mem_floor_gb"] = 8
        night = T0.replace(hour=23)
        self.once(night, [tk("T-1", "new")])
        self.assertIsNone(self.once(night + dt.timedelta(minutes=1), [tk("T-1", "review")]))
        self.assertIn("free memory", self.once(night + dt.timedelta(minutes=30), [tk("T-1", "review")], mem_gb=2.0))
        morning = T0.replace(hour=7, minute=5) + dt.timedelta(days=1)
        self.assertIn("T-1 ready for review", self.once(morning, [tk("T-1", "review")]))

    def test_review_at_2205_reaches_the_top_chat(self):   # the top chat and lead are agents, never held
        night = T0.replace(hour=22)
        self.once(night, [tk("T-1", "new")])
        self.assertIn("T-1 ready for review", self.once(night.replace(minute=5), [tk("T-1", "review")]))

    def test_daily_line_still_waits_for_morning(self):
        night = T0.replace(hour=23)
        self.assertIsNone(self.once(night, daily_line="$/merge today: $4"))
        morning = T0.replace(hour=7, minute=5) + dt.timedelta(days=1)
        self.assertIn("$/merge today", self.once(morning))

    def test_p0_review_or_blocked_is_urgent(self):
        def p0(tid, status):
            return {**tk(tid, status), "priority": "P0"}
        st: dict = {}
        W.tick(self.root, self.cfg, st, at=T0, tickets=[p0("T-1", "new"), p0("T-2", "new"), tk("T-3", "new")],
               slots_st={}, mem_gb=None)
        items = W.tick(self.root, self.cfg, st, at=T0, tickets=[p0("T-1", "review"), p0("T-2", "blocked"),
                       tk("T-3", "review")], slots_st={}, mem_gb=None)
        self.assertEqual({k.split(":")[1]: u for k, _, u, _ in items}, {"T-1": True, "T-2": True, "T-3": False})


class TestDelivery(Base):
    def test_outbox_when_no_lead_pane(self):
        self.cfg["lead"]["notify"] = "auto"
        self.cfg["lead"]["mode"] = "none"
        self.assertEqual(W.deliver(self.root, self.cfg, "[ak] hi"), "outbox")
        self.assertIn("[ak] hi", self.outbox())
        self.assertIn("[ak] hi", (self.r.state / "logs" / "watch.log").read_text())

    def test_tmux_pastes_one_line_then_enter(self):
        self.cfg["lead"].update(notify="tmux", tmux_target="s:lead.0")
        p, sent = self.tmux(idle)
        with p:
            self.assertEqual(W.deliver(self.root, self.cfg, "[ak] 2 things:\n- a\n- b"), "tmux")
        self.assertEqual(sent, [["-l", "[ak] 2 things: | - a | - b"], ["Enter"]])
        self.assertEqual(sent.st["submitted"], ["[ak] 2 things: | - a | - b"])
        self.assertLess(sent.calls.index("capture-pane"), sent.calls.index("send-keys"))

    def tmux(self, screen=None, mode="0", gone=False, clients="", owner_types="", owner_first="", lost=0):
        """A stub tmux for one chat pane (%1): its screen (a fixed one, or a function drawing the draft), copy-mode
        flag, the attached clients (`list-clients` output), and every key sent to it (`sent`; `sent.st` holds the
        draft and what Enter submitted). `owner_types`: the owner's keys, landing on the input line right after ours.
        `lost`: how many Enters the chat drops (after a reboot the Enter never registered)."""
        sent = _Keys()
        st = sent.st = {"draft": "", "submitted": []}
        sent.lost = lost
        sent.calls = []

        def run(a, **k):
            a = [x for x in a if x != "-u"]
            sent.calls.append(a[1])
            if a[1] == "display-message":
                out = f"{mode} %1\n" if "pane_in_mode" in a[-1] else "%1\n"
                return subprocess.CompletedProcess(a, 1 if gone else 0, out, "")
            if a[1] == "capture-pane":
                return subprocess.CompletedProcess(a, 0, screen(st["draft"]) if callable(screen) else screen, "")
            if a[1] == "list-clients":
                return subprocess.CompletedProcess(a, 0, clients() if callable(clients) else clients, "")
            keys = a[4:]
            sent.append(keys)
            if keys[0] == "-l":
                st["draft"] += owner_first + keys[1] + owner_types
            elif keys == ["Enter"] and sent.lost:
                sent.lost -= 1
            elif keys == ["Enter"]:
                st["submitted"].append(st["draft"])
                st["draft"] = ""
            elif keys[-1] == "BSpace":
                st["draft"] = st["draft"][:-int(keys[1])]
            return subprocess.CompletedProcess(a, 0, "", "")
        return mock.patch.object(W.subprocess, "run", side_effect=run), sent

    def test_a_carriage_return_or_control_character_never_acts_as_a_key(self):
        p, sent = self.tmux(idle)
        with p:
            self.assertTrue(W._send_tmux("%1", "stop\r/exit\r\nnext\x1b[A\x03 end"))
        self.assertEqual(sent, [["-l", "stop | /exit | next end"], ["Enter"]])

    def test_nothing_is_typed_over_a_draft_in_copy_mode_or_into_a_gone_pane(self):
        for kw, why in ((dict(screen=DRAFT), "draft"), (dict(screen=IDLE, mode="1"), "copy-mode"),
                        (dict(screen=IDLE, gone=True), "gone"), (dict(screen="$ ls\nREADME\n"), "no empty input line")):
            p, sent = self.tmux(**kw)
            with p:
                self.assertIn(why, W.send_problem("%1"))
                self.assertFalse(W._send_tmux("%1", "[ak] hi"))
                self.assertFalse(W.send_exit("%1"))
            self.assertEqual(sent, [], why)

    def test_exit_goes_only_to_a_chat_waiting_at_an_empty_input_line(self):
        for screen, why in ((BUSY, "mid-turn"), ("Do you trust this folder?\n 1. Yes\n 2. No\n", "no empty input line"),
                            (BOXED.replace("> ", "> half a thou"), "draft")):
            p, sent = self.tmux(screen)
            with p:
                self.assertIn(why, W.send_problem("%1", closing=True))
                self.assertFalse(W.send_exit("%1"))
            self.assertEqual(sent, [], why)
        for screen in (idle, suggestion, boxed):
            p, sent = self.tmux(screen)
            with p:
                self.assertTrue(W.send_exit("%1"), screen)
            self.assertEqual(sent, [["-l", "/exit"], ["Enter"]])
        p, sent = self.tmux(busy)                      # a message may still be typed mid-turn: the chat queues it
        with p:
            self.assertTrue(W._send_tmux("%1", "[ak] hi"))

    # the owner typing in the chat while the kit types a message there
    def test_owner_typing_after_the_check_is_never_submitted_or_changed(self):
        p, sent = self.tmux(idle, owner_types=" and also")          # his keys land after ours, before our Enter
        with p:
            self.assertFalse(W._send_tmux("%1", "[ak] hi"))
        self.assertEqual(sent.st["submitted"], [])
        self.assertNotIn(["Enter"], sent)
        self.assertTrue(sent.st["draft"].endswith(" and also"))     # left as it is: nothing of his deleted
        p, sent = self.tmux(idle, owner_first="please fix")          # his keys land before ours
        with p:
            self.assertIn("took the message back out", W.type_message("%1", "[ak] hi"))
        self.assertEqual(sent.st, {"draft": "please fix", "submitted": []})
        self.assertNotIn(["Enter"], sent)

    # after a reboot the whole message went in but its Enter never registered; the ticker then
    # saw "an unsent draft" for ever, and once the owner pressed Enter by hand the queued copy would go in again
    def test_a_lost_enter_is_pressed_again_until_the_line_clears(self):
        p, sent = self.tmux(idle, lost=2)
        with p:
            self.assertEqual(W.type_message("%1", "[ak] hi"), "")
        self.assertEqual(sent, [["-l", "[ak] hi"], ["Enter"], ["Enter"], ["Enter"]])
        self.assertEqual(sent.st, {"draft": "", "submitted": ["[ak] hi"]})

    def test_our_own_pending_text_gets_enter_only_never_a_second_paste(self):
        p, sent = self.tmux(idle, lost=99)
        with p:
            self.assertEqual(W.type_message("%1", "[ak] hi"), W.LEFT)        # not counted sent: it waits there
            self.assertEqual(sent.st["draft"], "[ak] hi")
            sent.lost = 0
            self.assertEqual(W.type_message("%1", "[ak] hi"), "")
        self.assertEqual([k for k in sent if k[0] == "-l"], [["-l", "[ak] hi"]])
        self.assertEqual(sent.st, {"draft": "", "submitted": ["[ak] hi"]})
        p, sent = self.tmux(idle, lost=99)
        with p:
            W.type_message("%1", "[ak] hi")
            self.assertIn("draft", W.type_message("%1", "[ak] other"))      # a different message: a draft as before
        self.assertEqual(sent.st["draft"], "[ak] hi")

    def test_a_long_message_in_a_scrolled_input_box_gets_enter_only(self):
        """A long message fills more lines than the input box shows; its top rule then says
        "↑ 1 more" and only the end is on screen. That end of exactly our text is still our own pending text."""
        msg = "[ak] " + " ".join(f"word{i}" for i in range(60))

        def tall(draft):
            if not draft:
                return idle("")
            head = "\x1b[38;5;244m" + "\u2500" * 3 + " \x1b[38;5;246m\u2191 1 more\x1b[38;5;244m " + "\u2500" * 20 + " acme's Assistant \u2500"
            return f"\u23fa Done.\n\n{head}\n\x1b[39m  {draft[-60:-30]}\n  {draft[-30:]}\n{_RULE}\n{_FOOT}"
        p, sent = self.tmux(tall, lost=99)
        with p:
            self.assertTrue(W.read_screen(tall(msg))["draft"].startswith("\u2026"))
            self.assertEqual(W.type_message("%1", msg), W.LEFT)
            sent.lost = 0
            self.assertEqual(W.type_message("%1", msg), "")
        self.assertEqual([k for k in sent if k[0] == "-l"], [["-l", msg]])
        self.assertEqual(sent.st["submitted"], [msg])
        self.assertFalse(W._same("\u2026word58 word59", "[ak] word59"))     # the shown end must be the end of ours
        self.assertFalse(W._same("word58 word59", msg))                  # not scrolled: all of it, exactly

    def test_a_scrolled_input_box_under_a_chat_title_is_read(self):
        """A long message to a chat in a 55x23 pane was typed but
        never sent. The box then shows only its end, and its top border carries both "↑ 5 more" and the chat's
        title; no prompt follows that border, so the box was not seen (draft None) and the message stayed typed.
        Screens captured from a real 55x23 Claude Code 2.1.346 pane, before and 0.5 s after the keys."""
        fx = Path(__file__).resolve().parent / "fixtures" / "screens"
        empty, typed = (fx / "t78-55x23-empty.txt").read_text(), (fx / "t78-55x23-typed.txt").read_text()
        line = (fx / "t78-line.txt").read_text()
        self.assertEqual(W.read_screen(empty)["draft"], "")
        self.assertTrue(W.read_screen(typed)["draft"].startswith("…and it looks broken."))
        self.assertTrue(W._is_ours(W.read_screen(typed)["draft"], line))
        p, sent = self.tmux(lambda d: typed if d else empty)
        with p:
            self.assertEqual(W.type_message("%1", line), "")
        self.assertEqual(sent.st["submitted"], [line])

    @staticmethod
    def under_a_panel(draft, rows=4, width=60):
        """A document panel open above the box; what the pane has no room for (the box's end) is not drawn."""
        panel = "\u256d" + "\u2500" * 40 + "\u256e\n\u2502  Plan for tonight\n\u2502  clear the prompt to comment\n\u2570" + "\u2500" * 40 + "\u256f\n\n"
        if len(draft) <= width:
            return panel + idle(draft).split("\n\n", 1)[-1]
        text = [draft[i:i + width] for i in range(0, len(draft), width)]
        up = max(0, len(text) - rows - 1)
        top = "\u2500" * 3 + (f" \u2191 {up} more " if up else "\u2500") + "\u2500" * 40
        shown = [("  " if up or i else "\u276f\u00a0") + x for i, x in enumerate(text[up:up + rows])]
        return panel + "\n".join([top, *shown])

    def test_a_box_whose_lower_edge_is_off_the_pane_is_not_read_as_empty(self):
        """It was: 110 messages piled up in one chat's box in 90 minutes, each noted as delivered."""
        short, tall = ("[ak] " + " ".join(f"word{i}" for i in range(n)) for n in (40, 400))
        for msg in (short, tall):
            draft = W.read_screen(self.under_a_panel(msg))["draft"]
            self.assertTrue(draft.endswith("\u2026"), draft)
            self.assertEqual(draft.startswith("\u2026"), msg is tall)
            self.assertTrue(W._is_ours(draft, msg))
            self.assertFalse(W._is_ours(draft, "[ak] another message that is long enough to matter"))
            p, sent = self.tmux(self.under_a_panel)
            with p:
                self.assertEqual(W.type_message("%1", msg), "")
            self.assertEqual(sent.st["submitted"], [msg])
            p, sent = self.tmux(self.under_a_panel, lost=99)
            with p:
                self.assertEqual(W.type_message("%1", msg), W.LEFT)
                self.assertEqual(W.type_message("%1", msg, pending=True), W.LEFT, "never taken for sent by hand")
                self.assertIn("draft", W.type_message("%1", "[ak] other"))
                sent.lost = 0
                self.assertEqual(W.type_message("%1", msg, pending=True), "")
            self.assertEqual([k for k in sent if k[0] == "-l"], [["-l", msg]])
        self.assertEqual(W.read_screen(self.under_a_panel(""))["draft"], "")
        titled = "\u2500\u2500 a long chat title (Branch) \u2500"
        self.assertEqual(W.read_screen(f"{titled}\n\u276f\u00a0my own\n  words")["draft"], "my own words\u2026")
        rule = "\u2500" * 40
        self.assertIsNone(W.read_screen(f"{rule}\n\n{rule}\n\u276f 1. Yes\n  2. No")["draft"])

    def test_the_watchers_own_queue_never_pastes_twice(self):
        """What an earlier pass left on the line gets its Enter first; a newer notice goes in after it."""
        with tempfile.TemporaryDirectory() as d, mock.patch.object(W, "watch_dir", lambda _r: Path(d)), \
                mock.patch.object(W, "_tmux_target", lambda _c: "%1"), mock.patch.object(W, "pane_ident", lambda _p: "%1 7"):
            p, sent = self.tmux(self.under_a_panel, lost=99)
            with p:
                self.assertTrue(W._try_queue(Path(d), {}, "[ak] first"))
                self.assertTrue(W._try_queue(Path(d), {}, "[ak] second"))
                self.assertTrue(W._try_queue(Path(d), {}, None))
                sent.lost = 0
                self.assertEqual(W._try_queue(Path(d), {}, None), "")
            self.assertEqual(sent.st["submitted"], ["[ak] first", "[ak] second"])
            self.assertFalse((Path(d) / "queued.json").exists())

    def test_a_wrapped_line_starting_with_a_quote_mark_keeps_it(self):
        """Only the box's first line carries the prompt; a wrapped line of the text may begin with ">"."""
        screen = idle("").replace("\x1b[39m❯\xa0\n", "\x1b[39m❯\xa0went out as ('\n  > &gt; <!channel>')\n")
        self.assertEqual(W.read_screen(screen)["draft"], "went out as (' > &gt; <!channel>')")
        self.assertEqual(W.read_screen(idle("> quoted"))["draft"], "> quoted")

    def test_our_text_misread_on_a_quiet_empty_line_is_left_for_enter_only(self):
        """Our text went into a line that was empty, nobody touched the pane, and the line ends with the end of
        ours, yet it does not read as exactly ours: LEFT (pending, Enter-only later), not "left as it is" for ever.
        No input line after the keys (a dialog took them) or the owner's keys meanwhile: not ours, as before."""
        msg = "[ak] " + " ".join(f"word{i}" for i in range(20))
        p, sent = self.tmux(lambda d: idle(d.replace("word3 ", "")))
        with p:
            self.assertEqual(W.type_message("%1", msg), W.LEFT)
        self.assertEqual(sent, [["-l", msg]])                           # nothing deleted, no Enter
        p, sent = self.tmux(lambda d: idle("") if not d else "Do you want to proceed?\n 1. Yes\n 2. No\n")
        with p:
            self.assertIn("left as it is", W.type_message("%1", msg))
        p, sent = self.tmux(lambda d: idle(d.replace("word3 ", "")))
        with mock.patch.object(W, "owner_active", side_effect=["", "the owner used this pane 1 s ago"]):
            with p:
                self.assertIn("owner used this pane", W.type_message("%1", msg))
        self.assertEqual(sent, [["-l", msg]])

    def test_a_long_message_folded_into_several_paste_chips_is_sent(self):
        """A 3,279-character message was folded by Claude Code into TWO chips,
        "[Pasted text #1][Pasted text #2]". Only one chip read as ours, so it was "left as it is", and every later
        pending try refused it as an unsent draft: two messages stuck for an hour. Several chips are ours: Enter.
        A pending one whose line holds only chips gets Enter only, never a second paste."""
        msg = "[Home] " + "x" * 3000
        chips = lambda d: idle("[Pasted text #1 +40 lines][Pasted text #2 +12 lines]" if d else "")
        p, sent = self.tmux(chips)
        with p:
            self.assertEqual(W.type_message("%1", msg), "")
        self.assertEqual(sent.st["submitted"], [msg])
        self.assertTrue(W._chips("[Pasted text #3][Pasted text #4]") and not W._chips("[Pasted text #3] and mine"))
        p, sent = self.tmux(chips, lost=1)
        with p:
            sent.st["draft"] = msg                                      # pasted before, its Enter lost
            self.assertEqual(W.type_message("%1", msg, pending=True), "")
        self.assertEqual([k for k in sent if k[0] == "-l"], [])         # no second paste
        self.assertEqual(sent.st["submitted"], [msg])
        p, sent = self.tmux(lambda d: idle("[Pasted text #1] please also fix" if d else ""))
        with p:
            sent.st["draft"] = "x"                                       # the owner's own text beside a chip
            self.assertIn("draft", W.type_message("%1", msg, pending=True))
        self.assertEqual(sent.st["submitted"], [])

    def test_a_long_message_folded_only_in_part_is_sent(self):
        """A 2,600-character message showed as "[Pasted text #154]" and the plain rest of it. It read as a
        person's draft, was refused 1,154 times, and three more messages waited behind it."""
        msg = "[webshop] " + " ".join(f"word{i}" for i in range(400))
        half = lambda d: idle("[Pasted text #154]" + d[1500:] if d else "")
        p, sent = self.tmux(half)
        with p:
            self.assertEqual(W.type_message("%1", msg), "")
        self.assertEqual(sent.st["submitted"], [msg])
        p, sent = self.tmux(half, lost=1)
        with p:
            sent.st["draft"] = msg                                      # pasted before, its Enter lost
            self.assertEqual(W.type_message("%1", msg, pending=True), "")
        self.assertEqual([k for k in sent if k[0] == "-l"], [])         # no second paste
        self.assertEqual(sent.st["submitted"], [msg])
        end = msg[1500:]
        for draft in ("[Pasted text #1]" + end, msg[:50] + "[Pasted text #1]" + end, msg[:50] + "[Pasted text #1 +3 lines]",
                      "[Pasted text #1]" + msg[700:900] + "[Pasted text #2]" + end, "\u2026word9[Pasted text #1]" + end):
            self.assertTrue(W._part_folded(draft, msg), draft[:60])
        for draft in ("[Pasted text #1]" + end + " and mine", "mine: [Pasted text #1]" + end, "[Pasted text #1] word399",
                      "[Pasted text #1]mine[Pasted text #2]" + end, "[Pasted text #1]", end, "", None):
            self.assertFalse(W._part_folded(draft, msg), str(draft)[:60])

    def test_an_outcome_that_may_leave_ours_on_the_line_is_marked(self):
        """"the input line changed ... left as it is" left our text in the box; it was
        queued without pending, and the ticker retyped it after the owner's Enter had sent the first copy.
        W.may_hold_ours names the results that may leave our characters there (LEFT, "left as it is"); a pending
        retry then never types over the owner's draft: Enter only on exactly ours, else it waits."""
        p, sent = self.tmux(idle, owner_types=" and also")
        with p:
            why = W.type_message("%1", "[ak] hi")
            self.assertIn("left as it is", why)
            self.assertTrue(W.may_hold_ours(why))
            n = len(sent)
            self.assertIn("draft", W.type_message("%1", "[ak] hi", pending=True))
        self.assertEqual(len(sent), n)                                  # nothing typed, no Enter
        self.assertEqual(sent.st["submitted"], [])
        self.assertTrue(W.may_hold_ours(W.LEFT))
        p, sent = self.tmux(idle, owner_first="please fix")
        with p:
            why = W.type_message("%1", "[ak] hi")
        self.assertIn("took the message back out", why)
        for why in (why, "", "an unsent draft is on its input line", "the pane is gone", "tmux refused the keys"):
            self.assertFalse(W.may_hold_ours(why), why)

    def test_enter_only_still_waits_for_the_owner_to_be_quiet(self):
        p, sent = self.tmux(idle, lost=99)
        with p:
            W.type_message("%1", "[ak] hi")
        n = len(sent)
        with mock.patch.object(W, "owner_active", return_value="the owner used this pane 2 s ago"):
            with p:
                self.assertIn("the owner used this pane", W.type_message("%1", "[ak] hi"))
        self.assertEqual(len(sent), n)

    def test_pending_text_the_owner_sent_by_hand_is_not_typed_again(self):
        p, sent = self.tmux(idle)
        with p:
            self.assertEqual(W.type_message("%1", "[ak] hi", pending=True), "")   # the line is empty: the owner pressed Enter
            self.assertEqual(sent, [])
            self.assertEqual(W.type_message("%1", "[ak] hi"), "")
        self.assertEqual(sent, [["-l", "[ak] hi"], ["Enter"]])

    def test_a_client_typing_in_the_pane_defers_one_elsewhere_does_not(self):
        recent = f"{int(time.time()) - 2}|%1\n{int(time.time()) - 500}|%9\n"
        p, sent = self.tmux(idle, clients=recent)
        with p:
            self.assertIn("owner used this pane", W.type_message("%1", "[ak] hi"))
            self.assertEqual(W.type_message("%1", "[ak] hi", owner_asked=True), "")   # a menu action just chosen
        self.assertEqual(sent.st["submitted"], ["[ak] hi"])
        p, sent = self.tmux(idle, clients=f"{int(time.time()) - 1}|%9\n{int(time.time()) - 30}|%1\n")
        with p:
            self.assertEqual(W.type_message("%1", "[ak] hi"), "")                  # quiet here; busy in another pane
        self.assertEqual(sent.st["submitted"], ["[ak] hi"])
        self.cfg.setdefault("watch", {})["owner_quiet_s"] = 60
        p, sent = self.tmux(idle, clients=f"{int(time.time()) - 30}|%1\n")
        with p:
            self.assertIn("owner used this pane", W.type_message("%1", "[ak] hi", cfg=self.cfg))
        self.assertEqual(sent, [])

    def test_deferred_messages_wait_and_go_later_as_one(self):
        self.cfg["lead"].update(notify="tmux", tmux_target="%1")
        typing = {"at": int(time.time())}
        p, sent = self.tmux(idle, clients=lambda: f"{typing['at']}|%1\n")
        with p:
            self.assertEqual(W.deliver(self.root, self.cfg, "[ak] T-1 blocked"), "outbox")
            self.assertEqual(W.deliver(self.root, self.cfg, "[ak] T-1 blocked\n[ak] T-2 ready for review"), "outbox")
            self.assertEqual(sent, [])                                    # nothing typed while the owner types
            self.assertIn("T-2 ready", self.outbox())                     # kept on file as before
            self.once(T0)                                                 # a tick: still typing, still waiting
            self.assertEqual(sent, [])
            typing["at"] -= 600                                           # the owner stopped
            self.once(T0 + dt.timedelta(minutes=1))
            self.once(T0 + dt.timedelta(minutes=2))                       # the queue is empty: nothing again
        self.assertEqual(sent.st["submitted"], ["[ak] T-1 blocked | [ak] T-2 ready for review"])
        self.assertFalse((W.watch_dir(self.root) / "queued.json").exists())

    def test_read_screen_input_box_titled_with_a_long_chat_title(self):
        """Claude Code labels the input box's top
        border with the chat's title and "(Branch)", here 165 columns wide; a label over 80 characters hid the box,
        so every ak projects say / ak home say to an idle chat queued with "no empty input line on screen"."""
        top = ("\u2500" * 53 + " [Home (main)] Home, urgent, owner-visible: duplicate replies went out (Sam got "
               "webshop's 11:21 re (Branch) \u2500")
        foot = "\u23f5\u23f5 bypass permissions on (shift+tab to cycle) \u00b7 \u2193 to manage"
        idle = "\n".join(["\u25cf Done.", "", top, "\u276f\u00a0", "\u2500" * 165, foot, "  \u23bf  2 agents running"])
        self.assertEqual(W.read_screen(idle), {"draft": "", "busy": False})
        self.assertEqual(W.read_screen(idle.replace("\u276f\u00a0", "\u276f hello there")),
                         {"draft": "hello there", "busy": False})
        self.assertEqual(W.read_screen(idle.replace(foot, foot + " \u00b7 esc to interrupt"))["busy"], True)

    def test_read_screen_title_leaves_few_dashes_before_it(self):
        """A long title on a 109-column pane left 7 dashes before
        it; the reader wanted 8, so the box was not seen ("no empty input line on screen"). Real screen, dim suggestion."""
        foot = "\u23f5\u23f5 bypass permissions on (shift+tab to cycle) \u00b7 esc to interrupt"
        for dashes in (7, 1):
            top = ("\x1b[38;5;244m" + "\u2500" * dashes + " yes, go ahead and remove that (cleanup). and what is this "
                   "main branch check for webshop? (Branch 3) \u2500")
            screen = "\n".join(["\u2736 Whirring\u2026 (13s \u00b7 \u2193 1.1k tokens)", "", top,
                                "\x1b[39m\u276f\u00a0\x1b[2mwhat's pending?\x1b[0m", "\x1b[38;5;244m" + "\u2500" * 109,
                                "\x1b[39m  " + foot])
            self.assertEqual(W.read_screen(screen)["draft"], "", dashes)
            self.assertEqual(W.read_screen(screen.replace("\x1b[2mwhat's pending?\x1b[0m", "typed"))["draft"], "typed")
        prose = "\n".join(["\u2500 a line of prose that is not above a prompt", "\u276f", "text"])
        self.assertEqual(W.read_screen(prose)["draft"], None)

    def test_read_screen(self):
        self.assertEqual(W.read_screen(IDLE), {"draft": "", "busy": False})
        self.assertEqual(W.read_screen(SUGGESTION), {"draft": "", "busy": False})      # dim text is not typed text
        self.assertEqual(W.read_screen(DRAFT), {"draft": "tell me about T-1", "busy": False})
        self.assertEqual(W.read_screen(BUSY), {"draft": "", "busy": True})
        self.assertEqual(W.read_screen(BOXED), {"draft": "", "busy": False})
        self.assertEqual(W.read_screen("$ ls\nREADME\n"), {"draft": None, "busy": False})

    def test_command_gets_the_line(self):
        out = self.r.base / "got.txt"
        self.cfg["lead"].update(notify="command", command=f"printf %s {{line}} > {out}")
        self.assertEqual(W.deliver(self.root, self.cfg, "[ak] it's done"), "command")
        self.assertEqual(out.read_text(), "[ak] it's done")


class TestProcess(Base):
    def test_run_stops_after_max_ticks_and_releases_the_lock(self):
        with mock.patch.object(W, "run_once", return_value=None):
            self.assertEqual(W.run(self.root, interval=0.01, max_ticks=2, dispatch=False), 0)
        self.assertIsNone(W.running_pid(self.root))

    def test_start_status_stop_by_pid(self):
        env = os.environ.copy()
        with mock.patch.dict(os.environ, {"AGENTRYKIT_ROOT": str(self.root)}):
            os.chdir(self.root)
            try:
                (self.root / ".agentrykit" / "config.toml").write_text(
                    NO_QUIET + '[watch]\ntick_seconds = 5\ndispatch = false\n[lead]\nmode = "none"\n')
                msg = W.start(self.root)
                self.assertIn("started the watcher", msg)
                pid = W.running_pid(self.root)
                self.assertTrue(pid)
                self.assertIn("already running", W.start(self.root))
                # a second foreground copy exits at once
                r = subprocess.run([sys.executable, "-m", "agentrykit", "watch", "run"], cwd=self.root,
                                   env=dict(env, PYTHONPATH=W._kit_path()), capture_output=True, text=True, timeout=20)
                self.assertIn("already running", r.stdout)
                self.assertIn(f"running (pid {pid})", W.status_text(self.root))
                self.assertIn("stopped the watcher", W.stop(self.root))
                self.assertIsNone(W.running_pid(self.root))
                self.assertEqual(W.stop(self.root), "watcher not running")
            finally:
                os.chdir(Path(__file__).resolve().parent.parent)
                if W.running_pid(self.root):
                    W.stop(self.root)

    def test_unit_runs_watch_run(self):
        f = W.write_unit(self.root, self.r.base / "units")
        self.assertTrue(f.name.startswith("agentrykit-watch-acme-app"))
        self.assertIn("-m agentrykit watch run", f.read_text())


if __name__ == "__main__":
    unittest.main()


def test_read_screen_labelled_rule_and_dim_suggestion():
    # Claude Code puts the chat's name on the lower rule and shows a grey (dim) prompt suggestion: an empty input
    # line, not the owner's draft. Before this the labelled rule hid the input line and the lead got no messages.
    rule = "─" * 60
    screen = "\n".join([
        "● done",
        rule,
        "\x1b[39m❯\xa0\x1b[2mok, ping me when it ships\x1b[0m",
        rule + " Acme Lead ─",
        "  ⏵⏵ bypass permissions on (shift+tab to cycle)",
    ])
    assert W.read_screen(screen) == {"draft": "", "busy": False}
    typed = screen.replace("\x1b[2mok, ping me when it ships\x1b[0m", "hello there")
    assert W.read_screen(typed)["draft"] == "hello there"


def test_dim_ghost_text_in_tmux_34_escapes_is_an_empty_line():
    """The ticker would not type while the input line showed a grey suggestion ("move T-3 up, start it
    now"). tmux 3.4's capture-pane -e merges attributes into one sequence (captured from a real tmux 3.4 pane):
    the cursor block on the ghost text is ESC[2;7m or ESC[7m, the ghost after it ESC[0;2m. Dim = ghost; a dim-looking
    colour number (38;5;2) or plain coloured text is still typed text."""
    ghost = "move T-63 up, start it now"
    for line in (f"\x1b[39m❯\xa0\x1b[2;7mm\x1b[0;2m{ghost[1:]}\x1b[0m",
                 f"\x1b[39m❯\xa0\x1b[7mm\x1b[0;2m{ghost[1:]}\x1b[0m",
                 f"\x1b[39m❯\xa0\x1b[2m\x1b[38;5;246m{ghost}\x1b[0m",
                 f"\x1b[39m❯\xa0\x1b[1;2m{ghost}\x1b[0m"):
        assert W.read_screen(idle("").replace("\x1b[39m❯\xa0\n", line + "\n"))["draft"] == "", repr(line)
    for line, typed in ((f"\x1b[39m❯\xa0\x1b[38;5;2mhello\x1b[39m", "hello"),
                        (f"\x1b[39m❯\xa0hello \x1b[7m \x1b[0m", "hello")):
        assert W.read_screen(idle("").replace("\x1b[39m❯\xa0\n", line + "\n"))["draft"] == typed, repr(line)


def test_a_title_wider_than_the_pane_leaves_no_dashes_before_it():
    """The chat's title filled the box's top rule, cut with "…", so the rule had
    no dashes before it, only " ─" after: the box was not found ("no empty input line on screen") and every message
    waited, though the line held only a dim suggestion. Captured from a real pane (capture-pane -e), busy and idle."""
    top = "\x1b[38;5;244m [Home (main)] Home, urgent, owner-visible: duplicat… ─"
    bottom = "\x1b[38;5;244m" + "─" * 55
    foot = "\x1b[39m  \x1b[38;5;211m⏵⏵ bypass permissions on\x1b[38;5;246m · esc to interrupt\x1b[39m"
    busy = "\n".join(["               \x1b[38;5;114m✔ Update installed · Restart to update\x1b[39m", top,
                      "\x1b[38;5;246m❯\xa0\x1b[39m", bottom, foot])
    assert W.read_screen(busy) == {"draft": "", "busy": True}
    idle = busy.replace("\x1b[38;5;246m❯\xa0\x1b[39m", "\x1b[39m❯\xa0\x1b[2mkeep the tu/tum warning\x1b[0m")
    idle = idle.replace("\x1b[38;5;246m · esc to interrupt", "")
    assert W.read_screen(idle) == {"draft": "", "busy": False}
    assert W.read_screen(idle.replace("\x1b[2mkeep the tu/tum warning\x1b[0m", "keep it"))["draft"] == "keep it"
    prose = "\n".join(["a line of prose that ends in a dash ─", "❯ 1. Yes", "text"])
    assert W.read_screen(prose)["draft"] is None


class TestNothingToDispatch(Base):
    """The dispatcher is not started for a board on which nothing waits for a chat or has one."""

    def test_only_a_waiting_or_running_ticket_starts_a_pass(self):
        b = B.board_for(self.root)
        from agentrykit import dispatch as D
        with mock.patch.object(W.subprocess, "run") as run, mock.patch.object(D, "only_waits", lambda root: False):
            run.return_value = mock.Mock(returncode=0, stderr="")
            for status, want in (("done", 0), ("blocked", 0), ("review", 0), ("parked", 0), ("triaged", 1), ("in-progress", 1), ("new", 1)):
                run.reset_mock()
                with mock.patch.object(B.Board, "all", lambda _b, s=status, **k: [{"id": "T-1", "status": s, "notes": []}]), \
                        mock.patch.object(B.Board, "last_unreadable", [], create=True):
                    W.dispatch_once(self.root)
                self.assertEqual(run.call_count, want, status)
            b.dir.mkdir(parents=True, exist_ok=True)
            (b.dir / "T-9.json").write_text("{half")
            W.dispatch_once(self.root)
            self.assertEqual(run.call_count, 2, "an unreadable board is the dispatcher's to say")

    def test_a_pass_that_only_waits_starts_no_dispatcher(self):
        from agentrykit import dispatch as D
        A = D.Action
        ticket = [{"id": "T-1", "status": "triaged", "notes": []}]
        with mock.patch.object(W.subprocess, "run") as run, mock.patch.object(D, "gather", lambda *a: None), \
                mock.patch.object(B.Board, "all", lambda _b, **k: ticket), \
                mock.patch.object(B.Board, "last_unreadable", [], create=True):
            run.return_value = mock.Mock(returncode=0, stderr="")
            for acts, want in (([A("skip", "T-1", reason="developer cap 8 reached")], 0), ([], 0),
                               ([A("skip", "T-1", reason="waits for sign-in hub: ask")], 1),       # its alert is the dispatcher's
                               ([A("skip", "T-2"), A("start", "T-1")], 1), ([A("requeue", "T-1")], 1), (None, 1)):
                run.reset_mock()
                decide = mock.Mock(return_value=acts) if acts is not None else mock.Mock(side_effect=ValueError("broken"))
                with mock.patch.object(D, "decide", decide):
                    W.dispatch_once(self.root)
                self.assertEqual(run.call_count, want, acts)

