"""In the strict tier a ticket lands only through the
owner's side: its clone's branch comes back as a bundle into a quarantine ref, the gate runs as `ak-gate` in a
fresh checkout of the rebased candidate, and main moves by compare-and-swap, then is recorded.

The uids are faked as in test_clones.py: the agent's verbs run in this process, the gate's in a separate python
process (AK_SIDE=gate) with its own GATE_HOME; sudo is not used. The boundary harness (row 13) runs the same
verbs as real second and third users (n2_main_commit, r3_9 gate isolation, chained)."""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import agent_entry as E
from agentrykit import akd
from agentrykit import clones as C
from agentrykit import merge as M
from agentrykit import ownerstate
from agentrykit import strict
from agentrykit import strict_merge as SM
from c_helpers import sh
from test_clones import Base as CloneBase, Gate

class Base(CloneBase):
    def setUp(self):
        super().setUp()
        self.gate_home = self.repo.base / "gate-home"
        self.gate = Gate(self.gate_home)
        for p in (mock.patch.object(SM, "GATE_HOME", str(self.gate_home)),
                  mock.patch.object(SM, "run_gate", self.gate)):
            p.start()
            self.addCleanup(p.stop)

    def work(self, ticket="T-1", files=None):
        path = self.new(ticket)
        with mock.patch.dict(os.environ, {"AK_SIDE": "agent"}):
            for name, text in (files or {"feature.txt": "f\n"}).items():
                (path / name).parent.mkdir(parents=True, exist_ok=True)
                (path / name).write_text(text)
            sh("git add -A . ':!.setup-ran' && git commit -qm work", path)
        return path

    def land(self, ticket="T-1", **kw):
        kw.setdefault("chat", True)
        return SM.land(self.root, ticket, cfg=self.cfg, agent_runner=self.agent, **kw)


class Lands(Base):
    def test_the_gate_runs_as_the_gate_user_on_the_candidate_and_main_moves_to_it(self):
        clone = self.work()
        main0 = self.head("main")
        res = self.land()
        self.assertEqual(res.code, M.OK, res.message)
        self.assertEqual(self.head("main"), res.head)
        self.assertEqual(sh("git rev-parse HEAD", clone), res.head)        # main was its base: no rebase
        self.assertEqual(sh(f"git rev-parse {res.head}~1", self.root), main0)
        self.assertEqual((self.root / "feature.txt").read_text(), "f\n")  # the owner's checkout followed
        self.assertEqual(ownerstate.recorded_main(self.root), res.head)
        run = self.gate.runs()[0]
        self.assertEqual(run[3], res.head)                                  # exactly the candidate sha
        self.assertEqual(run[-1], self.cfg["commands"]["gate"])             # main's gate command
        self.assertEqual(run[-2], self.cfg["commands"]["worktree_setup"])
        self.assertIn("ak-gate", res.message)
        # the gate's own mirror holds main; the run's checkout is gone; no candidate/incoming refs remain
        self.assertEqual(self.head("main", self.gate_home / "repos" / f"{self.pid}.git"), main0)
        self.assertEqual(list((self.gate_home / "runs").iterdir()), [])
        self.assertEqual(sh("git for-each-ref refs/agentrykit", self.root), "")
        self.assertEqual(list(self.xfer.iterdir()), [])
        self.assertEqual(len(sh("git worktree list", self.root).splitlines()), 1)

    def test_the_gate_ran_in_its_own_checkout_with_main_setup_first(self):
        self.cfg["commands"]["gate"] = 'test -f .setup-ran && pwd > "$GATE_PWD_FILE"'
        out = self.repo.base / "gate-pwd"
        self.work()
        with mock.patch.dict(os.environ, {"GATE_PWD_FILE": str(out)}):
            res = self.land()
        self.assertEqual(res.code, M.OK, res.message)
        self.assertTrue(out.read_text().startswith(str(self.gate_home / "runs") + os.sep))
        self.assertFalse((self.root / ".setup-ran").exists())

    def test_a_branch_behind_main_is_rebased_and_the_rebased_commit_is_gated(self):
        self.work()
        self.repo.commit_on(self.root, "other.txt", "o\n")
        ownerstate.record_main(self.root, self.head("main"))
        main1 = self.head("main")
        res = self.land()
        self.assertEqual(res.code, M.OK, res.message)
        self.assertEqual(sh(f"git rev-parse {res.head}~1", self.root), main1)
        self.assertEqual(self.gate.runs()[0][3], res.head)
        self.assertTrue((self.root / "other.txt").exists() and (self.root / "feature.txt").exists())

    def race(self, name, text):
        moved = []

        def move(args):
            if args[0] == "run" and not moved:
                self.repo.commit_on(self.root, name, text)
                ownerstate.record_main(self.root, self.head("main"))
                moved.append(self.head("main"))
        self.gate.before = move
        return moved

    def test_main_moving_on_the_tickets_file_during_the_gate_means_rebase_and_gate_again(self):
        lines = [f"{i}\n" for i in range(10)]
        self.repo.commit_on(self.root, "shared.txt", "".join(lines))
        ownerstate.record_main(self.root, self.head("main"))
        self.work(files={"shared.txt": "top\n" + "".join(lines[1:])})
        moved = self.race("shared.txt", "".join(lines[:9]) + "end\n")
        res = self.land()
        self.assertEqual(res.code, M.OK, res.message)
        self.assertEqual(res.gate_runs, 2)
        self.assertEqual(sh(f"git rev-parse {res.head}~1", self.root), moved[0])
        self.assertEqual(self.gate.runs()[1][3], res.head)

    def test_main_moving_on_other_files_during_the_gate_lands_on_the_green_run(self):
        self.work()
        moved = self.race("race.txt", "r\n")
        res = self.land()
        self.assertEqual(res.code, M.OK, res.message)
        self.assertEqual(res.gate_runs, 1)
        self.assertEqual(sh(f"git rev-parse {res.head}~1", self.root), moved[0])

    def test_nothing_to_merge(self):
        self.new()
        res = self.land()
        self.assertEqual(res.code, M.CANNOT)
        self.assertIn("nothing to merge", res.message)
        self.assertEqual(self.gate.calls, [])


class TimesOut(Base):
    def test_a_gate_timeout_is_its_own_result_not_red(self):
        """A gate stopped at commands.gate_timeout_min says so, exit 6, and is no `gate_failed`."""
        self.cfg["commands"]["gate"] = "sleep 30"
        self.cfg["commands"]["gate_timeout_min"] = 0.02
        self.work()
        main0 = self.head("main")
        res = self.land()
        self.assertEqual(res.code, M.TIMEOUT, res.message)
        self.assertIn("Not a failed gate", res.message)
        self.assertEqual(self.head("main"), main0)
        kinds = [e["kind"] for e in M.read_events(self.root)]
        self.assertIn("gate_timeout", kinds)
        self.assertNotIn("gate_failed", kinds)


class FastLaneAndPriority(Base):
    """docs-only lands with no gate run and no wait for the gate slot; --priority reorders the queue."""

    def test_docs_only_lands_without_a_gate_run_even_while_a_gate_holds_the_slot(self):
        from agentrykit import slots
        self.work(files={"docs/guide.md": "g\n"})
        with slots.acquire(self.root, "gate", self.cfg, label="a long gate"):
            res = self.land(wait_max=2)
        self.assertEqual(res.code, M.OK, res.message)
        self.assertEqual((res.gate_runs, self.gate.runs()), (0, []))
        self.assertEqual(self.head("main"), res.head)
        self.assertEqual(ownerstate.recorded_main(self.root), res.head)
        self.assertIn("fast lane", res.message)

    def test_code_still_runs_the_gate(self):
        self.work(files={"docs/guide.md": "g\n", "app.py": "x\n"})
        res = self.land()
        self.assertEqual((res.code, res.gate_runs), (M.OK, 1), res.message)

    def test_a_higher_priority_waiter_gets_the_gate_first(self):
        from agentrykit import slots
        self.work("T-1", files={"one.txt": "1\n"})
        self.work("T-2", files={"two.txt": "2\n"})
        order = []
        real = slots.acquire

        @contextlib.contextmanager
        def acquire(*a, **kw):
            with real(*a, **kw) as idx:
                order.append(kw["label"])
                yield idx

        def queued(n):
            end = time.monotonic() + 30
            while len(slots.status(self.root)["gate"]["waiting"]) < n:
                self.assertLess(time.monotonic(), end)
                time.sleep(0.05)
        out = {}
        with mock.patch.object(slots, "POLL", 0.05), mock.patch.object(SM.slots, "acquire", acquire):
            with real(self.root, "gate", self.cfg, label="holder"):
                a = threading.Thread(target=lambda: out.setdefault("T-1", self.land("T-1", priority=0)))
                a.start()
                queued(1)
                b = threading.Thread(target=lambda: out.setdefault("T-2", self.land("T-2", priority=4)))
                b.start()
                queued(2)
            a.join(60)
            b.join(60)
        self.assertEqual(order, ["merge T-2", "merge T-1"])
        self.assertEqual([out[t].code for t in ("T-1", "T-2")], [M.OK, M.OK], [r.message for r in out.values()])


class Refuses(Base):
    def test_a_red_gate_leaves_main_and_its_record_alone(self):
        self.work(files={"BROKEN": "x\n"})                     # main's gate is `test ! -e BROKEN`
        main0 = self.head("main")
        ownerstate.record_main(self.root, main0)
        rec0 = ownerstate.recorded_main(self.root)
        res = self.land()
        self.assertEqual(res.code, M.RED, res.message)
        self.assertEqual(self.head("main"), main0)
        self.assertEqual(ownerstate.recorded_main(self.root), rec0)
        self.assertIn("gate exited 1", res.message)
        logs = list((self.repo.state / "logs").glob("gate-T-1-*.log"))
        self.assertEqual(len(logs), 1)
        self.assertIn("gate as ak-gate", logs[0].read_text())

    def test_the_gate_command_comes_from_main_not_the_branch(self):
        """r3_9 class: a branch that rewrites the gate cannot pass it. The config change is a protected path, so a
        chat's request is refused before any gate; the owner landing it runs main's gate, which is red."""
        self.work(files={".agentrykit/config.toml": '[commands]\ngate = "true"\n', "BROKEN": "x\n"})
        main0 = self.head("main")
        res = self.land(chat=True)
        self.assertEqual(res.code, M.CANNOT)
        self.assertIn("owner", res.message)
        self.assertEqual(self.gate.runs(), [])
        res = self.land(chat=False)
        self.assertEqual(res.code, M.RED, res.message)
        self.assertEqual(self.gate.runs()[0][-1], "test ! -e BROKEN")
        self.assertEqual(self.head("main"), main0)

    def test_akd_asks_as_a_chat_even_though_it_runs_as_the_owner(self):
        """akd's uid is the owner's: the protected-path check must not read 'no chat above me' as the owner."""
        self.work(files={".claude/settings.json": "{}\n"})
        with mock.patch.object(M, "_human", return_value=True):
            res = self.land(chat=True)
        self.assertEqual(res.code, M.CANNOT)
        self.assertIn(".claude/settings.json", res.message)

    def test_a_conflict_goes_back_to_the_worker(self):
        self.work(files={"app.txt": "agent\n"})
        self.repo.commit_on(self.root, "app.txt", "owner\n")
        ownerstate.record_main(self.root, self.head("main"))
        main1 = self.head("main")
        res = self.land()
        self.assertEqual(res.code, M.CONFLICT)
        self.assertIn("app.txt", res.message)
        self.assertEqual(self.head("main"), main1)
        self.assertEqual(self.gate.runs(), [])
        self.assertEqual(len(sh("git worktree list", self.root).splitlines()), 1)

    def test_the_worker_sees_the_same_conflict_in_its_clone(self):
        """The agent mirror follows main on a conflict, so the instruction on the ticket reproduces it
        in the clone (a stale mirror would rebase cleanly and the merge would conflict again)."""
        from agentrykit.board import Board
        b = Board(self.repo.state)
        tid = b.add("developer", "x")["id"]
        b.claim(tid, "dev")
        b.update(tid, status="review")
        clone = self.work(tid, files={"app.txt": "agent\n"})
        self.repo.commit_on(self.root, "app.txt", "owner\n")
        ownerstate.record_main(self.root, self.head("main"))
        res = self.land(tid)
        self.assertEqual(res.code, M.CONFLICT)
        self.assertIn("git fetch origin main && git rebase origin/main", res.message)
        t = b.get(tid)
        self.assertEqual(t["status"], "triaged")
        self.assertIn("app.txt", t["notes"][-1]["text"])
        with mock.patch.dict(os.environ, {"AK_SIDE": "agent"}):
            r = subprocess.run("git fetch -q origin main && git rebase origin/main", shell=True, cwd=clone,
                               capture_output=True, text=True)
            self.assertNotEqual(r.returncode, 0)
            self.assertEqual(sh("git diff --name-only --diff-filter=U", clone), "app.txt")

    def test_a_hand_commit_on_main_stops_the_merge(self):
        self.work()
        ownerstate.record_main(self.root, self.head("main"))
        self.repo.commit_on(self.root, "hand.txt", "h\n")
        res = self.land()
        self.assertEqual(res.code, M.CANNOT)
        self.assertIn("accept-main", res.message)
        self.assertEqual(self.gate.calls, [])

    def test_frozen(self):
        self.work()
        M.frozen_file(self.root).write_text("release\n")
        self.assertEqual(self.land().code, M.FROZEN)

    def test_owner_git_never_runs_in_a_gate_repo(self):
        """The gate user's mirror and run checkouts are its own; a core.fsmonitor there must never fire as the
        owner (so too as ak-gate)."""
        self.work()
        self.land()
        marker = self.repo.base / "fsmon.log"
        hook = self.repo.base / "hook.sh"
        hook.write_text(f'#!/bin/sh\necho "${{AK_SIDE:-owner}}" >> {marker}\n')
        hook.chmod(0o755)
        sh(f"git config core.fsmonitor {hook}", self.gate_home / "repos" / f"{self.pid}.git")
        self.work("T-2", files={"two.txt": "2\n"})
        self.assertEqual(self.land("T-2").code, M.OK)
        sides = set(marker.read_text().split()) if marker.exists() else set()
        self.assertNotIn("owner", sides)


class GateSide(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "gate"
        self.gate = Gate(self.home)

    def test_arguments_cannot_leave_the_gate_dirs(self):
        sha = "a" * 40
        for args in (["repo", "head", "../x", "main"], ["repo", "fetch", "p", "main", "rel.bundle"],
                     ["run", "p", "../r", sha, "/x.bundle", "60", "--", "", "true"],
                     ["run", "p", "r", "nothex", "/x.bundle", "60", "--", "", "true"],
                     ["run", "p", "r", sha, "/x.bundle", "60", "--", "", ""],
                     ["run", "p", "r", sha, "/x.bundle", "60", "", "true"], ["rm", "-rf", "/"], []):
            r = self.gate(args)
            self.assertNotEqual(r.returncode, 0, args)
        self.assertFalse((self.home / "runs").exists())

    def test_entry_runs_the_gate_side_only_as_the_gate_user(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = E.main(["gate", "repo", "head", "p", "main"], is_gate=lambda: False)
        self.assertEqual(rc, 2)
        self.assertIn("ak-gate", err.getvalue())
        with mock.patch.object(SM, "GATE_HOME", str(self.home)), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(E.main(["gate", "repo", "head", "p", "main"], is_gate=lambda: True), 0)

    def test_a_gate_past_its_time_is_killed(self):
        co = self.home / "co"
        co.mkdir(parents=True)
        t0 = time.monotonic()
        with contextlib.redirect_stdout(io.StringIO()):
            rc = SM._shell("sleep 30", co, 0.5)
        self.assertEqual(rc, SM.TIMED_OUT)
        self.assertLess(time.monotonic() - t0, 10)


# ---------- akd: merge.request / merge.status (faked peers as in test_akd_board.py)

OWNER, AGENT = 1000, 2001


class Done:
    def __init__(self, code=0, message="merged T-1", head="b" * 40):
        self.code, self.message, self.head = code, message, head


class AkdMerge(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.store = akd.LaunchStore(self.tmp / "launches")
        self.ref = akd.ProjectRef(key="p", root=self.tmp / "p", state=self.tmp / "p" / "state", top="assistant")
        self.ref.root.mkdir()
        self.table = {1: (0, "1"), 100: (1, "41"), 200: (100, "42"), 110: (1, "51"), 210: (110, "52"),
                      900: (1, "90")}
        self.calls: list[tuple] = []
        self.gate_open = threading.Event()

        def merger(root, ticket, *, chat):
            self.calls.append((root, ticket, chat))
            self.gate_open.wait(5)
            return Done(message=f"merged {ticket}")
        self.broker = akd.Broker(store=self.store, owner_uid=OWNER, agent_uid=AGENT, gate_uid=None,
                                 proc_info=self.table.get, projects=lambda t: self.ref, home=lambda: self.tmp,
                                 merger=merger, jobs_dir=self.tmp / "jobs")

    def launch(self, role="developer", ticket="T-1", entry=100):
        rec = self.store.create(role=role, ticket=ticket, number="4", project="p")
        self.assertTrue(self.ask(entry, AGENT, {"op": "launch.get", "id": rec["id"]})["ok"])
        return rec

    def ask(self, pid, uid, req):
        return json.loads(self.broker.handle_line(akd.Peer(pid=pid, uid=uid),
                                                  json.dumps({"v": 1, **req}).encode()))

    def wait_done(self, jid, pid=200):
        for _ in range(200):
            r = self.ask(pid, AGENT, {"op": "merge.status", "job": jid})
            if r["ok"] and r["job"]["state"] == "done":
                return r["job"]
            time.sleep(0.02)
        self.fail("job never finished")

    def test_a_worker_merges_its_launch_ticket_as_a_chat_and_polls_the_job(self):
        self.launch()
        r = self.ask(200, AGENT, {"op": "merge.request"})
        self.assertTrue(r["ok"], r)
        self.assertEqual((r["job"]["ticket"], r["job"]["state"]), ("T-1", "running"))
        again = self.ask(200, AGENT, {"op": "merge.request", "ticket": "T-1"})
        self.assertEqual(again["job"]["id"], r["job"]["id"])           # one running job per ticket
        self.gate_open.set()
        job = self.wait_done(r["job"]["id"])
        self.assertEqual((job["code"], job["message"], job["by"]), (0, "merged T-1", "Developer 4 · T-1"))
        self.assertEqual(self.calls, [(self.ref.root, "T-1", True)])
        log = (self.ref.state / "logs" / "direct-actions.jsonl").read_text()
        self.assertIn('"verb": "merge"', log)

    def test_a_worker_cannot_merge_another_ticket(self):
        self.launch()
        r = self.ask(200, AGENT, {"op": "merge.request", "ticket": "T-2"})
        self.assertFalse(r["ok"])
        self.assertIn("own ticket", r["why"])
        self.assertEqual(self.calls, [])

    def test_a_lead_may_name_a_ticket(self):
        self.launch(role="lead", ticket="")
        self.gate_open.set()
        r = self.ask(200, AGENT, {"op": "merge.request", "ticket": "T-9"})
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.wait_done(r["job"]["id"])["ticket"], "T-9")

    def test_unknown_agents_owner_and_home_are_refused(self):
        r = self.ask(900, AGENT, {"op": "merge.request", "ticket": "T-1"})
        self.assertIn("unknown agent", r["why"])
        r = self.ask(900, OWNER, {"op": "merge.request", "ticket": "T-1"})
        self.assertIn("own terminal", r["why"])
        self.launch(role="home", ticket="", entry=110)
        r = self.ask(210, AGENT, {"op": "merge.request", "ticket": "T-1"})
        self.assertFalse(r["ok"])
        bad = self.ask(200, AGENT, {"op": "merge.request", "ticket": "../x"})
        self.assertFalse(bad["ok"])
        self.assertEqual(self.calls, [])

    def test_status_of_another_chats_job_is_refused(self):
        self.launch()
        jid = self.ask(200, AGENT, {"op": "merge.request"})["job"]["id"]
        self.launch(ticket="T-2", entry=110)
        r = self.ask(210, AGENT, {"op": "merge.status", "job": jid})
        self.assertFalse(r["ok"])
        self.assertFalse(self.ask(200, AGENT, {"op": "merge.status", "job": "../../x"})["ok"])
        self.gate_open.set()
        self.wait_done(jid)

    def test_a_merger_that_crashes_still_ends_its_job(self):
        def boom(root, ticket, *, chat):
            raise RuntimeError("disk full")
        self.broker.merger = boom
        self.launch()
        jid = self.ask(200, AGENT, {"op": "merge.request"})["job"]["id"]
        job = self.wait_done(jid)
        self.assertEqual(job["code"], 3)
        self.assertIn("disk full", job["message"])

    def test_jobs_are_owner_only_files(self):
        self.launch()
        jid = self.ask(200, AGENT, {"op": "merge.request"})["job"]["id"]
        self.gate_open.set()
        self.wait_done(jid)
        self.assertEqual(os.stat(self.tmp / "jobs").st_mode & 0o777, 0o700)
        self.assertEqual(os.stat(self.tmp / "jobs" / f"{jid}.json").st_mode & 0o777, 0o600)


class ClientMerge(unittest.TestCase):
    def test_the_agent_side_ak_merge_waits_for_the_job_and_returns_its_code(self):
        replies = [{"ok": True, "job": {"id": "ab" * 8, "ticket": "T-1", "state": "running"}},
                   {"ok": True, "job": {"id": "ab" * 8, "ticket": "T-1", "state": "running"}},
                   {"ok": True, "job": {"id": "ab" * 8, "ticket": "T-1", "state": "done", "code": 1,
                                        "message": "gate failed (1)\x1b[2J"}}]
        sent, said = [], []
        with mock.patch.object(akd, "request", lambda req: (sent.append(req), replies.pop(0))[1]):
            rc = akd.client_merge(None, sleep=lambda s: None, out=lambda s, err: said.append((s, err)))
        self.assertEqual(rc, 1)
        self.assertEqual([r["op"] for r in sent], ["merge.request", "merge.status", "merge.status"])
        self.assertNotIn("ticket", sent[0])                       # akd takes the ticket from the launch
        self.assertEqual(said[-1], ("gate failed (1)", True))     # escapes dropped

    def test_ak_merge_as_the_agent_user_goes_to_akd(self):
        with mock.patch.object(akd, "agent_side", return_value=True), \
                mock.patch.object(akd, "client_merge", return_value=0) as cm:
            rc = M._cmd_merge(mock.Mock(accept_main=False, train=None, ticket=None))
        self.assertEqual(rc, 0)
        cm.assert_called_once_with(None)
        with mock.patch.object(akd, "agent_side", return_value=True), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(M._cmd_merge(mock.Mock(accept_main=True, train=None, ticket=None)), M.CANNOT)


class OwnerCli(Base):
    def test_owner_ak_merge_in_strict_lands_the_clone_through_the_gate_user(self):
        self.work()
        with mock.patch.object(strict, "tier", return_value=strict.STRICT), \
                mock.patch.object(M, "repo_root", return_value=self.root), \
                mock.patch.object(C, "run_agent", self.agent), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            rc = M._cmd_merge(mock.Mock(accept_main=False, train=None, ticket="T-1", priority=0, wait_max=None))
        self.assertEqual(rc, M.OK)
        self.assertIn("ak-gate", out.getvalue())
        self.assertEqual(len(self.gate.runs()), 1)
        self.assertTrue((self.root / "feature.txt").exists())


if __name__ == "__main__":
    unittest.main()
