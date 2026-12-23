"""`ak strict on|off|remove|status`, parked tickets
resume in clones, doctor's first line names the tier, and in the strict tier `ak up` starts nothing until
`ak doctor` passes.

Nothing here runs sudo or touches this machine: the setup, akd, the doctor and the agent user are stand-ins, and
`ak-agent-entry repo <verb>` runs in this process (tests/test_clones.py's Agent)."""
from __future__ import annotations

import contextlib
import io
import json
import os
import stat
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agentrykit import board as B
from agentrykit import clones as C
from agentrykit import doctor as D
from agentrykit import ownerstate
from agentrykit import strict
from agentrykit import strict_migrate as M
from agentrykit import trust as T
from agentrykit import up as U
from agentrykit import util
from agentrykit._ccommon import ticket_branch
from c_helpers import sh
from test_clones import Base
from test_strict_setup import FakeHost, OWNER


class Fakes:
    """Everything `strict on` reaches outside this repo, recorded."""

    def __init__(self, test, *, in_group=True, doctor_rc=0, setup_rc=0):
        self.test = test
        self.calls: list[str] = []
        self.in_group = in_group
        self.doctor_rc = doctor_rc
        self.setup_rc = setup_rc

    def kw(self):
        return dict(runner=self.test.agent, setup=self.setup, start_akd=self.start, stop_akd=self.stop,
                    doctor=self.doctor, in_group=lambda: self.in_group, host=FakeHost())

    def setup(self, dry_run):
        self.calls.append(f"setup dry={dry_run}")
        return self.setup_rc

    def start(self):
        self.calls.append("akd start")
        return "started akd (pid 1)"

    def stop(self):
        self.calls.append("akd stop")
        return "stopped akd (pid 1)"

    def doctor(self, root):
        self.calls.append("doctor")
        return self.doctor_rc, ([] if self.doctor_rc == 0 else ["FAIL  shared dir  x"])


class Migrate(Base):
    def setUp(self):
        super().setUp()
        self.board = B.Board(B.kit_state_dir(self.root))
        p = mock.patch.object(strict, "_exists", lambda name: True)     # "the agent user exists"
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch("agentrykit.owner.owner_only", lambda what: None)     # "the owner's own terminal"
        p.start()
        self.addCleanup(p.stop)

    def run_m(self, fn, *, fakes=None, **kw):
        fakes = fakes or Fakes(self)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = fn(self.root, out=print, **fakes.kw(), **kw)
        return rc, out.getvalue(), fakes

    def wt_with_commit(self, ticket="T-5", text="work\n"):
        """A ticket worked on in a worktree before strict mode: a branch with a commit of its own."""
        wt = self.repo.base / "wt" / ticket
        sh(f"git worktree add -q -b {ticket_branch(ticket)} {wt} main", self.root)
        self.repo.commit_on(wt, "feature.txt", text, "wip")
        return wt


class On(Migrate):
    def test_refuses_while_a_ticket_is_in_progress_and_changes_nothing(self):
        t = self.board.add("developer", "busy")
        self.board.update(t["id"], status="in-progress", owner="Developer 1")
        rc, out, f = self.run_m(M.turn_on)
        self.assertEqual(rc, 1)
        self.assertIn(t["id"], out)
        self.assertIn("--park", out)
        self.assertEqual(strict.tier(), strict.GUARD_ONLY)
        self.assertEqual(f.calls, [])

    def test_park_parks_the_running_tickets_and_goes_on(self):
        t = self.board.add("developer", "busy")
        self.board.update(t["id"], status="in-progress", owner="Developer 1")
        rc, out, _ = self.run_m(M.turn_on, park=True)
        self.assertEqual(rc, 0, out)
        got = self.board.get(t["id"])
        self.assertEqual(got["status"], "parked")
        self.assertIn("strict", got["notes"][-1]["text"])
        self.assertEqual(strict.tier(), strict.STRICT)

    def test_dry_run_prints_every_step_and_changes_nothing(self):
        old = T._old_file(self.root)
        old.parent.mkdir(parents=True, exist_ok=True)
        old.write_text(json.dumps({"commands": {"commands.gate": "x"}}))
        self.wt_with_commit()
        rc, out, f = self.run_m(M.turn_on, dry_run=True)
        self.assertEqual(rc, 0, out)
        for step in ("setup", "trust", "go-rwx", "mirror", "T-5", "safety", "akd", "doctor"):
            self.assertIn(step, out)
        self.assertIn("dry run: nothing changed", out)
        self.assertTrue(old.exists())
        self.assertFalse(T._file(self.root).exists())
        self.assertEqual(strict.tier(), strict.GUARD_ONLY)
        self.assertEqual(f.calls, ["setup dry=True"])
        self.assertEqual(self.agent.calls, [])

    def test_on_moves_trust_locks_state_seeds_the_mirror_records_strict_and_starts_akd(self):
        old = T._old_file(self.root)
        old.parent.mkdir(parents=True, exist_ok=True)
        old.write_text(json.dumps({"commands": {"commands.gate": "h"}}))
        loose = util.state_dir(self.root) / "loose.txt"
        loose.write_text("x")
        os.chmod(loose, 0o666)
        self.wt_with_commit("T-5")
        rc, out, f = self.run_m(M.turn_on)
        self.assertEqual(rc, 0, out)
        # 3. trust moved, the old file gone
        self.assertFalse(old.exists())
        self.assertEqual(json.loads(T._file(self.root).read_text())["commands"], {"commands.gate": "h"})
        # 4. go-rwx
        self.assertEqual(stat.S_IMODE(loose.stat().st_mode) & 0o077, 0)
        # 5. the mirror has main and the parked ticket's branch
        mirror = C.mirror_path(self.pid)
        self.assertEqual(sh("git rev-parse refs/heads/main", mirror), self.head("main"))
        self.assertEqual(sh(f"git rev-parse refs/heads/{ticket_branch('T-5')}", mirror),
                         self.head(ticket_branch("T-5")))
        # 7, 8
        self.assertEqual(strict.tier(), strict.STRICT)
        self.assertEqual(strict.owner_uid(), os.getuid())
        self.assertEqual(f.calls, ["setup dry=False", "akd start", "doctor"])
        self.assertIn("ak doctor passes", out)

    def test_a_merged_or_fresh_branch_is_not_seeded(self):
        sh(f"git branch {ticket_branch('T-9')} main", self.root)
        rc, out, _ = self.run_m(M.turn_on)
        self.assertEqual(rc, 0, out)
        r = sh("git for-each-ref --format='%(refname)' refs/heads/agentrykit/", C.mirror_path(self.pid))
        self.assertEqual(r, "")

    def test_running_it_again_changes_nothing_more(self):
        self.wt_with_commit("T-5")
        self.assertEqual(self.run_m(M.turn_on)[0], 0)
        rc, out, _ = self.run_m(M.turn_on)
        self.assertEqual(rc, 0, out)
        self.assertEqual(strict.tier(), strict.STRICT)

    def test_a_failed_setup_stops_before_anything_moves(self):
        rc, out, f = self.run_m(M.turn_on, fakes=Fakes(self, setup_rc=1))
        self.assertEqual(rc, 1)
        self.assertEqual(f.calls, ["setup dry=False"])
        self.assertEqual(strict.tier(), strict.GUARD_ONLY)

    def test_state_on_a_filesystem_without_modes_is_refused(self):
        with mock.patch("agentrykit.strict_setup.no_modes", lambda host, p: "drvfs"):
            rc, out, _ = self.run_m(M.turn_on)
        self.assertEqual(rc, 1)
        self.assertIn("drvfs", out)
        self.assertEqual(strict.tier(), strict.GUARD_ONLY)

    def test_before_the_owner_is_in_the_group_it_stops_and_says_log_in_again(self):
        rc, out, f = self.run_m(M.turn_on, fakes=Fakes(self, in_group=False))
        self.assertEqual(rc, 1)
        self.assertIn("log out", out.lower())
        self.assertEqual(strict.tier(), strict.GUARD_ONLY)
        self.assertNotIn("akd start", f.calls)
        self.assertEqual(self.agent.calls, [])

    def test_a_failing_doctor_is_reported_and_the_exit_says_so(self):
        rc, out, _ = self.run_m(M.turn_on, fakes=Fakes(self, doctor_rc=1))
        self.assertEqual(rc, 1)
        self.assertIn("shared dir", out)
        self.assertIn("ak up", out)
        self.assertEqual(strict.tier(), strict.STRICT)     # the switch is made; ak up waits for the doctor

    def test_a_chat_cannot_turn_it_on(self):
        with mock.patch("agentrykit.owner.owner_only", lambda what: f"{what}: run it in your own terminal"):
            rc, out, f = self.run_m(M.turn_on)
        self.assertEqual(rc, 2)
        self.assertIn("own terminal", out)
        self.assertEqual(f.calls, [])


class Resume(Migrate):
    def test_a_parked_ticket_resumes_in_its_clone_with_its_commits(self):
        self.wt_with_commit("T-5", "half done\n")
        self.assertEqual(self.run_m(M.turn_on)[0], 0)
        path = self.new("T-5")
        self.assertEqual((path / "feature.txt").read_text(), "half done\n")
        self.assertEqual(sh("git rev-parse --abbrev-ref HEAD", path), ticket_branch("T-5"))

    def test_a_new_ticket_still_starts_on_main(self):
        self.wt_with_commit("T-5")
        self.assertEqual(self.run_m(M.turn_on)[0], 0)
        path = self.new("T-6")
        self.assertFalse((path / "feature.txt").exists())

    def test_seed_names_are_checked(self):
        rc = self.agent(["seed", self.pid, "../x", "/tmp/a.bundle"]).returncode
        self.assertEqual(rc, 2)


class Off(Migrate):
    def test_off_brings_clone_work_home_drops_the_record_and_stops_akd(self):
        self.assertEqual(self.run_m(M.turn_on)[0], 0)
        path = self.new("T-7")
        (path / "x.txt").write_text("from the clone\n")
        C.commit(self.root, "T-7", "clone work", ["x.txt"], runner=self.agent)
        rc, out, f = self.run_m(M.turn_off)
        self.assertEqual(rc, 0, out)
        self.assertEqual(sh(f"git show {ticket_branch('T-7')}:x.txt", self.root), "from the clone")
        self.assertEqual(strict.tier(), strict.GUARD_ONLY)
        self.assertIn("akd stop", f.calls)
        self.assertTrue(path.exists())                 # off deletes nothing

    def test_off_does_not_overwrite_a_branch_that_went_its_own_way(self):
        wt = self.wt_with_commit("T-8", "owner side\n")
        self.assertEqual(self.run_m(M.turn_on)[0], 0)
        path = self.new("T-8")
        (path / "y.txt").write_text("y\n")
        C.commit(self.root, "T-8", "more", ["y.txt"], runner=self.agent)
        self.repo.commit_on(wt, "other.txt", "o\n")          # meanwhile the owner moved the branch on
        mine = self.head(ticket_branch("T-8"))
        rc, out, _ = self.run_m(M.turn_off)
        self.assertEqual(rc, 0, out)
        self.assertIn(C.INCOMING + "T-8", out)
        self.assertEqual(self.head(ticket_branch("T-8")), mine)
        self.assertEqual(sh(f"git show {C.INCOMING}T-8:y.txt", self.root), "y")

    def test_off_refuses_while_a_ticket_is_in_progress(self):
        self.assertEqual(self.run_m(M.turn_on)[0], 0)
        t = self.board.add("developer", "busy")
        self.board.update(t["id"], status="in-progress", owner="Developer 1")
        rc, out, _ = self.run_m(M.turn_off)
        self.assertEqual(rc, 1)
        self.assertEqual(strict.tier(), strict.STRICT)


class Remove(unittest.TestCase):
    def installed_host(self):
        h = FakeHost()
        h.files["/etc/passwd"] += ("ak-agent:x:991:990::/var/lib/agentrykit-agent:/usr/sbin/nologin\n"
                                   "ak-gate:x:992:990::/var/lib/agentrykit-gate:/usr/sbin/nologin\n")
        h.files["/etc/group"] += f"ak-agents:x:990:{OWNER}\n"
        h.files["/etc/cron.deny"] = "ak-agent\nak-gate\n"
        h.files["/etc/at.deny"] = "ak-agent\nak-gate\n"
        h.files[f"/etc/sudoers.d/agentrykit-{OWNER}"] = "x"
        h.stats["/opt/agentrykit"] = ("root", "root", 0o755)
        h.stats[f"/var/lib/agentrykit/{OWNER}"] = (OWNER, "ak-agents", 0o750)
        return h

    def test_the_plan_removes_users_group_sudoers_dirs_deny_lines_and_acls(self):
        cmds = [" ".join(c) for s in M.remove_plan(OWNER, ["/home/robin/.claude"], self.installed_host(),
                                                  home="/home/robin") for c in s.cmds]
        text = "\n".join(cmds)
        for want in ("userdel --remove ak-agent", "userdel --remove ak-gate", "groupdel ak-agents",
                     f"rm -f /etc/sudoers.d/agentrykit-{OWNER}", "rm -rf /opt/agentrykit",
                     f"rm -rf /var/lib/agentrykit/{OWNER}", "/etc/cron.deny", "/etc/at.deny",
                     "setfacl -R -x g:ak-agents,d:g:ak-agents /home/robin/.claude"):
            self.assertIn(want, text)
        self.assertLess(text.index("setfacl"), text.index("groupdel"))   # names resolve only while the group exists
        self.assertTrue(all(c.startswith("sudo ") or c.startswith("setfacl") for c in cmds))

    def test_nothing_installed_is_nothing_to_do(self):
        self.assertEqual(M.remove_plan(OWNER, ["/home/robin/.claude"], FakeHost(), home="/home/robin"), [])

    def test_remove_dry_run_runs_nothing(self):
        h = self.installed_host()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = M.remove(None, dry_run=True, yes=False, host=h, owner=OWNER, claude_dirs=["/home/robin/.claude"],
                          home="/home/robin", off=lambda **kw: 0)
        self.assertEqual(rc, 0)
        self.assertIn("userdel", out.getvalue())
        self.assertEqual(h.ran, [])


class StatusAndDoctorLine(unittest.TestCase):
    def test_safety_line_per_tier(self):
        with mock.patch.object(strict, "tier", return_value=strict.STRICT):
            self.assertEqual(M.safety_line({}), "safety: strict (agents run as ak-agent)")
        with mock.patch.object(strict, "tier", return_value=strict.GUARD_ONLY), \
                mock.patch("agentrykit.contained.unavailable", return_value=None):
            self.assertTrue(M.safety_line({"launch": {"sandbox": "auto"}}).startswith("safety: contained"))
            self.assertEqual(M.safety_line({"launch": {"sandbox": "off"}}),
                             "safety: guard only — agents run as you; see SAFETY.md")
        with mock.patch.object(strict, "tier", return_value=strict.GUARD_ONLY), \
                mock.patch("agentrykit.contained.unavailable", return_value="no bwrap"):
            self.assertTrue(M.safety_line({}).startswith("safety: guard only"))

    def test_doctor_prints_the_tier_first(self):
        d = D.Doctor(Path("/nowhere"), None)
        d.add("fail", "x", "broken")
        d.safety = "safety: guard only — agents run as you; see SAFETY.md"
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            D._show(d, SimpleNamespace(quiet=False, verbose=False))
        self.assertTrue(out.getvalue().startswith("safety: guard only"), out.getvalue())

    def test_doctor_run_sets_the_line_and_json_carries_it(self):
        from agentrykit.cli import main
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.object(M, "safety_line", return_value="safety: X"):
            main(["doctor", "--json", "--dir", str(Path.cwd())])
        self.assertEqual(json.loads(out.getvalue())["safety"], "safety: X")

    def test_status_names_tier_setup_and_next_step(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch("agentrykit.strict_setup.installed", return_value=False):
            rc = M.cmd_status(SimpleNamespace())
        self.assertEqual(rc, 0)
        self.assertIn("safety: ", out.getvalue())
        self.assertIn("ak strict on", out.getvalue())


class UpWaitsForDoctor(unittest.TestCase):
    def go(self, tier, doctor_rc, doctor=None):
        seen = []

        def run(argv):
            seen.append(argv)
            return 0
        out = io.StringIO()
        with mock.patch.object(strict, "tier", return_value=tier), \
                mock.patch.object(M, "doctor_result", doctor or mock.Mock(return_value=(doctor_rc, ["FAIL  akd  x"]))), \
                mock.patch.object(U, "start_akd"), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = U.up(no_attach=True, run=run, watcher=lambda r, c: "w")
        return rc, seen, out.getvalue()

    def test_strict_and_doctor_fails_starts_nothing(self):
        rc, seen, out = self.go(strict.STRICT, 1)
        self.assertEqual((rc, seen), (1, []))
        self.assertIn("ak doctor", out)
        self.assertIn("akd", out)

    def test_strict_and_doctor_passes_starts(self):
        rc, seen, _ = self.go(strict.STRICT, 0)
        self.assertEqual(rc, 0)
        self.assertEqual(seen[0], ["cockpit", "up", "--no-attach"])

    def test_other_tiers_do_not_ask_the_doctor(self):
        rc, seen, _ = self.go(strict.GUARD_ONLY, 1, doctor=mock.Mock(side_effect=AssertionError("asked")))
        self.assertEqual(rc, 0)


if __name__ == "__main__":
    unittest.main()
