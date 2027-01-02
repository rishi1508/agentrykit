"""ak reap: idle worker chats by screen, and orphaned heavy-queue jobs. The machine is a fake Host."""
import json
import os
import unittest

from agentrykit import reap as RP
from agentrykit._ccommon import load_config

from c_helpers import TempRepo

CFG = """
[roles.lead]
kind = "solo"
[roles.developer]
kind = "team"
"""
IDLE = "some output\n> \n"
WORKING = "✻ Thinking… (12s · esc to interrupt)\n"


class FakeHost:
    def __init__(self, screen=IDLE, mem=16.0):
        self.t = 1_000_000.0
        self.screens = {"%1": screen}
        self.kids: dict[str, list[str]] = {}
        self.comms = {"100": "claude"}
        self.parents: dict[str, str] = {}
        self.cmds: dict[str, str] = {}
        self.envs: dict[str, list[str]] = {}
        self.ages: dict[str, float] = {}
        self.files: dict[str, str] = {}
        self.screen_on: set = set()
        self.killed: list[str] = []
        self.unset: list[str] = []
        self.mem = mem

    def host(self) -> RP.Host:
        return RP.Host(
            children=lambda p: self.kids.get(p, []), capture=lambda pane: self.screens.get(pane, ""),
            alive=lambda p: p in self.comms or p in self.cmds, comm=lambda p: self.comms.get(p, ""),
            cmdline=lambda p: self.cmds.get(p, ""), cwd=lambda p: "/tmp", environ=lambda p: self.envs.get(p, []),
            parent=lambda p: self.parents.get(p, ""), age=lambda p: self.ages.get(p, 0.0),
            on_screen=lambda s: self.screen_on, kill=self.killed.append, unset_ticket=self.unset.append,
            read_file=lambda f: self.files.get(f, ""), now=lambda: self.t, mem_gb=lambda: self.mem)


def pane(ticket="T-5", role="developer"):
    return [{"pane": "%1", "pid": "100", "window": "dev-1", "ticket": ticket, "role": role}]


class ReapTest(unittest.TestCase):
    def setUp(self):
        self.repo = TempRepo(CFG)
        self.root = self.repo.root
        self.cfg = load_config(self.root)
        from agentrykit import board as B
        self.board = B.Board(B.kit_state_dir(self.root, self.cfg))
        self.t5 = self.board.add("developer", "Build a thing", status="in-progress")

    def tearDown(self):
        self.repo.cleanup()

    def run_pass(self, fh, minutes, panes=None, dry=False, tickets=None):
        """First look, then the same screen `minutes` later."""
        tickets = tickets if tickets is not None else self.board.all()
        RP.run_once(self.root, self.cfg, host=fh.host(), panes=panes or pane(self.t5["id"]), tickets=tickets)
        fh.t += minutes * 60
        return RP.run_once(self.root, self.cfg, host=fh.host(), panes=panes or pane(self.t5["id"]),
                           tickets=tickets, dry=dry)

    def test_in_progress_chat_idle_two_hours_is_closed_and_requeued(self):
        fh = FakeHost()
        self.assertEqual(self.run_pass(fh, 100), [])
        fh.t += 25 * 60
        lines = RP.run_once(self.root, self.cfg, host=fh.host(), panes=pane(self.t5["id"]), tickets=self.board.all())
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("closing developer:T-1 in %1", lines[0])
        self.assertEqual(fh.killed, ["100"])
        self.assertEqual(fh.unset, ["%1"])
        t = self.board.get(self.t5["id"])
        self.assertEqual(t["status"], "triaged")
        self.assertIn("sat idle 125 min (waiting on a background job) and was closed to free memory (ak reap)",
                      t["notes"][-1]["text"])
        self.assertIn("closing developer:T-1", (self.repo.state / "logs" / "reap.log").read_text())

    def test_a_working_screen_or_a_changed_screen_is_never_idle(self):
        fh = FakeHost(screen=WORKING)
        self.assertEqual(self.run_pass(fh, 300), [])
        fh = FakeHost()
        RP.run_once(self.root, self.cfg, host=fh.host(), panes=pane(self.t5["id"]), tickets=self.board.all())
        fh.t += 200 * 60
        fh.screens["%1"] = "new output\n"
        self.assertEqual(RP.run_once(self.root, self.cfg, host=fh.host(), panes=pane(self.t5["id"]),
                                     tickets=self.board.all()), [])

    def test_low_memory_closes_after_fifteen_minutes(self):
        fh = FakeHost(mem=1.0)          # under mem_floor_gb (4) + 2
        lines = self.run_pass(fh, 16)
        self.assertEqual(len(lines), 1, lines)

    def test_a_plugins_server_is_no_background_work(self):
        """Every chat has some as children, so a chat that stood still was never closed."""
        fh = FakeHost()
        fh.kids["100"] = ["200"]
        fh.comms["200"], fh.cmds["200"] = "node", "node\0/home/x/.claude/plugins/some/server.js"
        self.assertEqual(len(self.run_pass(fh, 121)), 1)

    def test_an_open_question_and_a_wait_for_the_limits_reset_keep_the_chat(self):
        for screen in (" Bash command\n   touch x\n Do you want to proceed?\n \u276f 1. Yes\n   2. No\n",
                       "Usage limit reached \u00b7 limit resets 3:10am\nContinuing automatically at 3:10am \u00b7 esc to cancel\n\u276f \n"):
            self.assertEqual(self.run_pass(FakeHost(screen=screen), 200), [], screen)

    def test_urgent_background_child_and_heavy_queue_keep_the_chat(self):
        fh = FakeHost()
        fh.kids["100"] = ["200"]
        fh.comms["200"] = "bash"
        fh.cmds["200"] = "/bin/bash\0-c\0source /home/x/.claude/shell-snapshots/snapshot-bash-1.sh && sleep 9999"
        self.assertEqual(self.run_pass(fh, 200), [], "a live background shell is work")
        fh = FakeHost()
        fh.kids["100"] = ["200"]
        fh.comms["200"] = "bash"
        fh.kids["200"] = []
        # waiting in a project heavy queue file
        self.cfg.setdefault("reap", {})["queue_files"] = ["q"]
        fh.files[str(self.root / "q")] = "200\n"
        self.assertEqual(self.run_pass(fh, 200), [])
        p0 = self.board.add("developer", "[P0] fire", status="in-progress", priority="P0")
        fh = FakeHost()
        self.assertEqual(self.run_pass(fh, 300, panes=pane(p0["id"])), [], "urgent tickets are never closed")

    def test_ticket_not_in_progress_closes_after_five_minutes_without_requeue(self):
        self.board.update(self.t5["id"], status="review", note="merged")
        fh = FakeHost()
        self.assertEqual(self.run_pass(fh, 4), [])
        fh.t += 2 * 60
        lines = RP.run_once(self.root, self.cfg, host=fh.host(), panes=pane(self.t5["id"]), tickets=self.board.all())
        self.assertEqual(len(lines), 1)
        self.assertIn("is review", lines[0])
        self.assertEqual(self.board.get(self.t5["id"])["status"], "review")

    def test_requeued_ticket_closes_its_chat_at_the_first_look_unless_a_turn_runs(self):
        """Dispatch waits for the old chat of a requeued ticket; a chat at a prompt never leaves alone."""
        self.board.requeue(self.t5["id"], "stuck at a prompt")
        fh = FakeHost(screen="Do you want to proceed?\n> 1. Yes\n")
        lines = RP.run_once(self.root, self.cfg, host=fh.host(), panes=pane(self.t5["id"]), tickets=self.board.all())
        self.assertEqual(len(lines), 1)
        self.assertIn("back in the queue", lines[0])
        self.assertEqual(fh.killed, ["100"])
        self.assertEqual(self.board.get(self.t5["id"])["status"], "triaged")   # not requeued twice
        fh = FakeHost(screen=WORKING)
        self.assertEqual(RP.run_once(self.root, self.cfg, host=fh.host(), panes=pane(self.t5["id"]),
                                     tickets=self.board.all()), [])

    def test_untasked_chat_closes_after_an_hour_unless_on_screen_and_solo_roles_are_skipped(self):
        fh = FakeHost()
        fh.screen_on = {f"{__import__('agentrykit.launch', fromlist=['x']).session_name(self.cfg)}:dev-1"}
        self.assertEqual(self.run_pass(fh, 90, panes=pane("")), [])
        fh = FakeHost()
        self.assertEqual(len(self.run_pass(fh, 61, panes=pane(""))), 1)
        fh = FakeHost()
        self.assertEqual(self.run_pass(fh, 500, panes=pane("", role="lead")), [])

    def test_first_look_uses_the_done_line(self):
        import time
        fh = FakeHost()
        lt = time.localtime(fh.t - 3 * 3600)
        h12 = lt.tm_hour % 12 or 12
        fh.screens["%1"] = f"✻ Brewed for 3m · done {h12}:{lt.tm_min:02d} {'pm' if lt.tm_hour >= 12 else 'am'}\n> \n"
        lines = RP.run_once(self.root, self.cfg, host=fh.host(), panes=pane(self.t5["id"]), tickets=self.board.all())
        self.assertEqual(len(lines), 1, "idle since the done line, 3 h ago")

    def test_dry_run_changes_nothing(self):
        fh = FakeHost()
        lines = self.run_pass(fh, 130, dry=True)
        self.assertEqual(len(lines), 1)
        self.assertEqual(fh.killed, [])
        self.assertEqual(self.board.get(self.t5["id"])["status"], "in-progress")

    def test_orphan_queue_job_is_killed_only_when_its_tickets_are_closed(self):
        self.cfg.setdefault("reap", {})["queue_files"] = ["q"]
        fh = FakeHost()
        fh.files[str(self.root / "q")] = "300\n301\n302\n"
        done = self.board.add("developer", "old", status="done")
        fh.cmds.update({"300": f"bash\0run-e2e.sh\0{done['id']}", "301": f"bash\0x.sh\0{self.t5['id']}",
                        "302": "bash\0merge-to-main.sh\0T-99"})
        fh.ages.update({"300": 900, "301": 900, "302": 900})
        lines = RP.run_once(self.root, self.cfg, host=fh.host(), panes=[], tickets=self.board.all())
        self.assertEqual(fh.killed, ["300"], lines)
        self.assertIn("stopping heavy-queue job 300", lines[0])
        fh.killed.clear()
        fh.ages["300"] = 60              # too young
        RP.run_once(self.root, self.cfg, host=fh.host(), panes=[], tickets=self.board.all())
        self.assertEqual(fh.killed, [])

    def test_orphan_naming_a_ticket_the_board_does_not_know_is_spared(self):
        # a reaper reading a stale board saw every newer ticket as unknown, took unknown for
        # "closed", and TERMed detached QA rigs of in-progress tickets after 10 min in the queue.
        self.cfg.setdefault("reap", {})["queue_files"] = ["q"]
        fh = FakeHost()
        fh.files[str(self.root / "q")] = "310\n311\n"
        done = self.board.add("developer", "old", status="done")
        fh.cmds.update({"310": "bash\0run.sh\0T-99999", "311": f"bash\0run.sh\0T-99999\0{done['id']}"})
        fh.ages.update({"310": 900, "311": 900})
        RP.run_once(self.root, self.cfg, host=fh.host(), panes=[], tickets=self.board.all())
        self.assertEqual(fh.killed, [])

    def test_orphan_of_a_lost_account_is_killed(self):
        self.cfg.setdefault("reap", {}).update(queue_files=["q"], lost_file="lost")
        fh = FakeHost()
        fh.files[str(self.root / "q")] = "400\n"
        fh.files[str(self.root / "lost")] = "/acc/two\n"
        fh.cmds["400"] = "bash\0gate.sh"
        fh.parents["400"] = "500"
        fh.comms["500"] = "claude"
        fh.envs["500"] = ["CLAUDE_CONFIG_DIR=/acc/two"]
        RP.run_once(self.root, self.cfg, host=fh.host(), panes=[], tickets=self.board.all())
        self.assertEqual(fh.killed, ["400"])

    def test_due_needs_enabled_and_waits_every_seconds(self):
        self.assertFalse(RP.due(self.root, self.cfg, at=1000))
        self.cfg.setdefault("reap", {})["enabled"] = True
        self.assertTrue(RP.due(self.root, self.cfg, at=1000))
        self.assertFalse(RP.due(self.root, self.cfg, at=1060))
        self.assertTrue(RP.due(self.root, self.cfg, at=1121))

    def test_state_file_is_written(self):
        fh = FakeHost()
        RP.run_once(self.root, self.cfg, host=fh.host(), panes=pane(self.t5["id"]), tickets=self.board.all())
        self.assertIn("%1", json.loads((self.repo.state / "watch" / "reap.json").read_text()))


class PaletteTest(unittest.TestCase):
    def test_reap_and_sweep_are_in_the_palette(self):
        from agentrykit import boardpane  # noqa: F401 - registers the builtins
        from agentrykit import palette as PL
        names = {e.name for e in PL.entries()}
        for n in ("reap.dry", "reap.now", "reap.toggle", "sweep.dry", "sweep.now", "sweep.drift", "sweep.live",
                  "sweep.toggle"):
            self.assertIn(n, names)
        self.assertTrue(all(PL.get(n).run for n in ("reap.now", "sweep.now", "sweep.live")))


if __name__ == "__main__":
    unittest.main()
