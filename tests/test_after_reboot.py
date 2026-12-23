"""After a reboot (P2 lifecycle): doctor names tickets left in progress with no chat, and dispatch
does not start an already merged ticket again."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import _ccommon as CC
from agentrykit import board as B
from agentrykit import config as C
from agentrykit import dispatch as DP
from agentrykit import doctor as D
from agentrykit import init_wizard as W
from agentrykit import launch as L
from agentrykit import util
from agentrykit.detect import Found

MACHINE = {"system.os": Found("linux", "t"), "system.cores": Found(8, "t"), "system.ram_gb": Found(32.0, "t"),
           "tools.tmux": Found("tmux 3.4", "t"), "tools.claude": Found("1.0", "t"), "tools.git": Found("git", "t")}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.root = d / "acme-app"
        util.run(["git", "init", "-q", "-b", "main", str(self.root)], check=True)
        util.run(["git", "-C", str(self.root), "-c", "user.email=a@example.invalid", "-c", "user.name=a",
                  "commit", "-q", "--allow-empty", "-m", "x"], check=True)
        self.env = mock.patch.dict(os.environ, {
            "AGENTRYKIT_STATE_DIR": str(d / "state"), "AGENTRYKIT_PROFILE": str(d / "profile.toml"),
            "AGENTRYKIT_ROLES_DIR": str(d / "user-roles"), "CLAUDE_CONFIG_DIR": str(d / "claude-home"),
            "AGENTRYKIT_REGISTRY": str(d / "projects.toml")})
        self.env.start()
        out = []
        self.acct = d / "claude-acc"   # every chat needs a login
        self.acct.mkdir()
        rc = W.run_init(self.root, interactive=False, out=out.append, machine=MACHINE, home=d,
                        flags={"set": W.parse_sets(["commands.gate=true", f"claude.config_dir={self.acct}"]), "no_verify": True, "no_commit": True})
        self.assertEqual(rc, 0, out)
        self.cfg = C.load(self.root)
        self.state = self.cfg.state_dir
        self.board = B.Board(self.state)
        self.tid = self.board.add("developer", "fix the login page")["id"]
        self.board.claim(self.tid, "dev-1", pane="%7")

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()


class DoctorTest(Base):
    def doctor(self, live):
        d = D.Doctor(self.root, self.cfg)
        d.check_tools = lambda: None
        with mock.patch.object(L, "live_panes", return_value=live):
            rc = d.run()
        self.fixers = {d.checks[i].name: f for i, f in d.fixers.items()}
        return rc, {c.name: c for c in d.checks}

    def test_a_ticket_in_progress_with_no_chat_is_not_ready(self):
        rc, checks = self.doctor(set())
        self.assertEqual(rc, 1)
        c = checks["stuck tickets"]
        self.assertEqual(c.status, "fail")
        self.assertIn(self.tid, c.detail)
        self.assertIn("ak up", c.fix)

    def test_a_ticket_whose_chat_is_alive_is_fine(self):
        rc, checks = self.doctor({"%7"})
        self.assertEqual(rc, 0, [(c.name, c.detail) for c in checks.values() if c.status == "fail"])
        self.assertNotIn("stuck tickets", checks)

    def test_after_a_reboot_a_reused_pane_id_does_not_hide_the_lost_chat(self):
        """Tmux numbers panes from %0 again, so %7 may be another chat now."""
        with mock.patch.dict(os.environ, {"AGENTRYKIT_BOOT_ID": "a-later-boot"}):
            rc, checks = self.doctor({"%7"})
            self.assertEqual(rc, 1)
            self.assertIn(self.tid, checks["stuck tickets"].detail)
            self.fixers["stuck tickets"]()
        t = self.board.get(self.tid)
        self.assertEqual(t["status"], "triaged")
        self.assertIn(DP.REBOOT, t["notes"][-1]["text"])


class DispatchTest(Base):
    def run_requeue(self):
        acts = [DP.Action("requeue", self.tid, "developer", reason="its chat (dev-1) is gone")]
        lines = []
        DP.execute(self.root, self.cfg.tree(), self.state, acts, log=lines.append)
        return self.board.get(self.tid), "\n".join(lines)

    def test_a_merged_ticket_goes_to_review_not_back_in_the_queue(self):
        CC.log_event(self.root, "merged", tickets=[self.tid], head="abc1234", ts="2999-01-01T00:00:00+00:00")
        t, log = self.run_requeue()
        self.assertEqual(t["status"], "review", log)
        self.assertIn("already merged", t["notes"][-1]["text"])
        self.assertIn("abc1234", t["notes"][-1]["text"])

    def test_a_merge_from_an_earlier_round_does_not_count(self):
        CC.log_event(self.root, "merged", tickets=[self.tid], head="abc1234", ts="2000-01-01T00:00:00+00:00")
        self.board.requeue(self.tid, "more to do")
        self.board.claim(self.tid, "dev-2", pane="%8")       # claimed again after that merge
        t, log = self.run_requeue()
        self.assertEqual(t["status"], "triaged", log)

    def test_an_unmerged_ticket_is_requeued_as_before(self):
        t, log = self.run_requeue()
        self.assertEqual(t["status"], "triaged", log)


if __name__ == "__main__":
    unittest.main()
