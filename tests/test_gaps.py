"""Crash recovery after a reboot, an opt-in OS sandbox per
chat, and team identity on board notes."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import board as B
from agentrykit import config as C
from agentrykit import dispatch as D
from agentrykit import guard as G
from agentrykit import launch as L
from agentrykit import settings as S
from agentrykit import util


def cfg(**over):
    d = C.default_tree()
    d["project"]["name"] = "acme-app"
    return B.normalise(B._merge(d, over))


class StateCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "acme"
        self.root.mkdir()
        self.state = Path(self.tmp.name) / "state"
        self.env = mock.patch.dict(os.environ, {"AGENTRYKIT_STATE_DIR": str(self.state),
                                                "XDG_STATE_HOME": str(Path(self.tmp.name) / "xdg"),
                                                "AGENTRYKIT_BOOT_ID": "boot-1"})
        self.env.start()
        self.board = B.Board(self.state)

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def claimed(self, title="fix login", pane="%3"):
        tid = self.board.add("developer", title)["id"]
        self.board.claim(tid, "dev-1", account="/acct/a", pane=pane)
        return tid


class RebootTest(StateCase):
    def test_a_claim_records_the_boot(self):
        tid = self.claimed()
        self.assertEqual(self.board.get(tid)["claim"]["boot"], "boot-1")

    def decide(self, boot, live):
        ip = [t for t in self.board.all() if t["status"] == "in-progress"]
        return D.decide(D.Inputs([], ip, [], cfg(), live_panes=live, boot=boot))

    def test_a_claim_from_an_earlier_boot_is_lost_even_when_its_pane_id_is_live_again(self):
        tid = self.claimed(pane="%3")
        acts = [a for a in self.decide("boot-2", {"%3"}) if a.act == "requeue"]
        self.assertEqual([a.ticket for a in acts], [tid])
        self.assertTrue(acts[0].reason.startswith(D.REBOOT))
        self.assertEqual(acts[0].account, "", "a reboot is not the account's fault: it must not rest")

    def test_same_boot_and_a_live_pane_is_left_alone(self):
        self.claimed(pane="%3")
        self.assertEqual([a for a in self.decide("boot-1", {"%3"}) if a.act == "requeue"], [])

    def test_an_old_claim_without_a_boot_falls_back_to_the_pane_check(self):
        tid = self.claimed(pane="%3")
        with self.board.lock():
            t = self.board.get(tid)
            del t["claim"]["boot"]
            self.board._write(t)
        self.assertEqual([a for a in self.decide("boot-2", {"%3"}) if a.act == "requeue"], [])
        acts = [a for a in self.decide("boot-2", set()) if a.act == "requeue"]
        self.assertFalse(acts[0].reason.startswith(D.REBOOT))

    def test_unknown_boot_never_counts_as_a_reboot(self):
        tid = self.claimed()
        self.assertFalse(D.lost_in_reboot(self.board.get(tid), ""))

    def test_reboots_are_not_restarts_and_do_not_reset_the_row(self):
        died = {"by": "dispatch", "at": "2026-01-10T10:00:00+00:00", "text": "requeued: its chat (dev) is gone"}
        boot = {"by": "dispatch", "at": "2026-01-10T11:00:00+00:00", "text": f"requeued: {D.REBOOT}: its chat (dev)"}
        t = {"notes": [died, boot, died, boot]}
        self.assertEqual(D.restarts(t)[0], 2)
        self.assertEqual(D.reboots(t), 1)
        self.assertEqual(D.reboots({"notes": [boot, boot]}), 2)

    def lose_in_reboot(self, tid, boot):
        with mock.patch.dict(os.environ, {"AGENTRYKIT_BOOT_ID": boot}):
            ip = [t for t in self.board.all() if t["status"] == "in-progress"]
            acts = D.decide(D.Inputs([], ip, [], cfg(limits={"max_restarts": 3}), live_panes=set(), boot=boot))
            D.execute(self.root, cfg(limits={"max_restarts": 3}), self.state, acts, log=lambda s: None)

    def test_requeued_after_a_reboot_without_a_death_and_blocked_when_it_keeps_happening(self):
        tid = self.claimed()
        for i in range(2, 5):
            self.lose_in_reboot(tid, f"boot-{i}")
            t = self.board.get(tid)
            if t["status"] != "blocked":
                self.assertEqual(t["status"], "triaged")
                self.assertEqual(D.restarts(t)[0], 0, "a reboot is not a death")
                self.assertIsNone(D.next_try(t, D._dt.datetime.now().astimezone()), "no backoff after a reboot")
                with mock.patch.dict(os.environ, {"AGENTRYKIT_BOOT_ID": f"boot-{i}"}):
                    self.board.claim(tid, "dev-1", pane="%1")
        t = self.board.get(tid)
        self.assertEqual(t["status"], "blocked")
        self.assertIn("3 reboots in a row", t["notes"][-1]["text"])
        self.assertFalse(D.load_resting(self.state, D._dt.datetime.now().astimezone()))


class SandboxTest(StateCase):
    def test_off_turns_it_off(self):
        # the default is now auto (tests/test_contained.py)
        self.assertIsNone(L.sandbox_settings(cfg(launch={"sandbox": "off"}), self.state, self.root))

    def test_worktree_mode_confines_bash_writes(self):
        util.run(["git", "init", "-q", str(self.root)], check=True)
        box = L.sandbox_settings(cfg(launch={"sandbox": "worktree", "sandbox_domains": ["github.com"]}),
                                 self.state, self.root)["sandbox"]
        self.assertTrue(box["enabled"] and box["failIfUnavailable"] and box["autoAllowBashIfSandboxed"])
        self.assertFalse(box["allowUnsandboxedCommands"])
        self.assertIn(str(self.state), box["filesystem"]["allowWrite"])
        # the main checkout's .git is no longer writable (tests/test_contained.py GitDirTest)
        self.assertIn(str(self.root / ".git"), [str(Path(p)) for p in box["filesystem"]["denyWrite"]])
        self.assertEqual(box["network"], {"allowedDomains": ["github.com"]})

    def test_merged_into_the_guards_one_settings_json(self):
        argv = ["--dangerously-skip-permissions", "--settings", G.launch_settings()]
        out = L.with_settings(argv, {"sandbox": {"enabled": True}})
        self.assertEqual(out.count("--settings"), 1)
        got = json.loads(out[out.index("--settings") + 1])
        self.assertIn("hooks", got)
        self.assertTrue(got["sandbox"]["enabled"])
        out = L.with_settings(["--permission-mode", "acceptEdits"], {"sandbox": {"enabled": True}})
        self.assertEqual(json.loads(out[-1]), {"sandbox": {"enabled": True}})

    def test_only_the_human_changes_it(self):
        for key in ("launch.sandbox", "launch.sandbox_domains"):
            self.assertTrue(S.human_only(key), key)
            self.assertTrue(G.HUMAN_KEYS_RE.match(key), key)


class IdentityTest(StateCase):
    def test_a_chats_note_names_the_human_it_works_for(self):
        with mock.patch.object(B, "human", return_value="Asha"):
            tid = self.board.add("developer", "x", by="Asha")["id"]
            with mock.patch.dict(os.environ, {"AGENTRYKIT_NAME": "acme Developer · T-1"}):
                self.board.update(tid, note="found it")
            self.board.update(tid, note="thanks", by="Asha")
        notes = self.board.get(tid)["notes"]
        self.assertNotIn("for", notes[0])
        self.assertEqual(notes[1]["for"], "Asha")
        self.assertEqual(B.who(notes[1]), "acme Developer · T-1 (Asha)")
        self.assertEqual(B.who(notes[2]), "Asha")

    def test_tools_writing_notes_name_the_human_too(self):
        with mock.patch.object(B, "human", return_value="Ravi"):
            n = B.make_note("2026-01-01T00:00:00+00:00", "dispatch", "requeued")
        self.assertEqual(n["for"], "Ravi")

    def test_old_notes_without_for_still_show(self):
        self.assertEqual(B.who({"by": "dev-1", "at": "x", "text": "y"}), "dev-1")


if __name__ == "__main__":
    unittest.main()
