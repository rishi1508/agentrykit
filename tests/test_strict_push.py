"""In the strict tier only the owner's side pushes or
deploys. `merge.push`, PR mode and `ak push-branch` read effective_approvals() as the owner and push with the
owner's git, from main or from the ticket's quarantine ref; `commands.deploy|release` run only from a checkout of
the recorded main sha, only when the owner has turned that approval off. Agents ask akd (`push.branch`,
`deploy.request`, `approvals.read`); they hold no credentials, so their own `git push` fails at the remote
(boundary row r3_10_push).

Same fakes as test_strict_merge.py: the agent and gate verbs run in this process / a child process, no sudo. The
remote is a bare repo on disk; `gh` is a stub script on PATH."""
from __future__ import annotations

import contextlib
import io
import json
import os
import stat
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import akd
from agentrykit import merge as M
from agentrykit import ownerstate
from agentrykit import strict_push as SP
from c_helpers import sh
from test_strict_merge import Base as MergeBase, OWNER, AGENT


class Base(MergeBase):
    def setUp(self):
        super().setUp()
        self.remote = self.repo.base / "remote.git"
        sh(f"git init -q --bare -b main {self.remote}", self.repo.base)
        sh(f"git remote add origin {self.remote} && git push -q origin main", self.root)
        ownerstate.record_main(self.root, self.head("main"))

    def allow(self, key="push", repo=True, owner=True):
        if repo:
            self.cfg.setdefault("approvals", {})[key] = False
        if owner:
            ownerstate.set_owner_approval(self.root, key, False)

    def remote_head(self, ref):
        return sh(f"git rev-parse --verify -q {ref} || true", self.remote)


# ---------- merge.push: main goes to the remote after a strict land, only when the owner allowed pushing

class PushMain(Base):
    def setUp(self):
        super().setUp()
        self.cfg.setdefault("merge", {})["push"] = True

    def test_a_land_pushes_main_when_merge_push_and_the_owner_allowed_it(self):
        self.allow()
        self.work()
        res = self.land()
        self.assertEqual(res.code, M.OK, res.message)
        self.assertEqual(self.remote_head("main"), res.head)
        self.assertIn("pushed", res.message)

    def test_no_push_while_approvals_push_is_on(self):
        before = self.remote_head("main")
        self.work()
        res = self.land()
        self.assertEqual(res.code, M.OK, res.message)          # the merge stands
        self.assertEqual(self.remote_head("main"), before)
        self.assertIn("not pushed", res.message)
        self.assertIn("approvals.push", res.message)

    def test_the_repo_file_alone_cannot_turn_push_off(self):
        """A branch (or a sed) that writes approvals.push = false in the repo is not the owner's copy."""
        self.allow(owner=False)
        before = self.remote_head("main")
        self.work()
        res = self.land()
        self.assertEqual(self.remote_head("main"), before)
        self.assertIn("not pushed", res.message)

    def test_merge_push_off_pushes_nothing(self):
        self.cfg["merge"]["push"] = False
        self.allow()
        before = self.remote_head("main")
        self.work()
        res = self.land()
        self.assertEqual(res.code, M.OK, res.message)
        self.assertEqual(self.remote_head("main"), before)
        self.assertNotIn("push", res.message)

    def test_push_main_refuses_a_main_the_gate_did_not_leave(self):
        self.allow()
        self.repo.commit_on(self.root, "hand.txt", "h\n")       # a commit on main outside the gate
        before = self.remote_head("main")
        msg = SP.push_main(self.root, self.cfg)
        self.assertIn("not pushed", msg)
        self.assertEqual(self.remote_head("main"), before)


# ---------- ak push-branch: the ticket's quarantine ref, never the agent's repo

class PushBranch(Base):
    def push(self, ticket="T-1", **kw):
        kw.setdefault("chat", True)
        return SP.push_branch(self.root, ticket, cfg=self.cfg, agent_runner=self.agent, **kw)

    def test_the_ticket_branch_is_pushed_from_the_quarantine_ref(self):
        self.allow()
        clone = self.work()
        main0 = self.head("main")
        res = self.push()
        self.assertEqual(res.code, M.OK, res.message)
        tip = sh("git rev-parse HEAD", clone)
        self.assertEqual(self.remote_head("refs/heads/agentrykit/T-1"), tip)
        self.assertEqual(sh("git rev-parse refs/agentrykit/incoming/T-1", self.root), tip)
        self.assertEqual(self.head("main"), main0)              # main untouched, here and there
        self.assertEqual(self.remote_head("main"), main0)
        self.assertEqual(self.gate.calls, [])                   # a push is not a merge

    def test_a_second_push_updates_the_branch(self):
        self.allow()
        clone = self.work()
        self.assertEqual(self.push().code, M.OK)
        with mock.patch.dict(os.environ, {"AK_SIDE": "agent"}):
            sh("git commit -q --allow-empty -m more", clone)
        res = self.push()
        self.assertEqual(res.code, M.OK, res.message)
        self.assertEqual(self.remote_head("refs/heads/agentrykit/T-1"), sh("git rev-parse HEAD", clone))

    def test_refused_while_approvals_push_is_on(self):
        self.work()
        res = self.push()
        self.assertEqual(res.code, M.CANNOT)
        self.assertIn("approvals.push", res.message)
        self.assertEqual(self.remote_head("refs/heads/agentrykit/T-1"), "")

    def test_a_branch_touching_protected_paths_needs_the_owner_when_a_chat_asks(self):
        """Pushing a branch can start the remote's CI with the repo's secrets: same rule as landing it."""
        self.allow()
        self.work(files={".agentrykit/config.toml": "[commands]\ngate = \"true\"\n"})
        res = self.push()
        self.assertEqual(res.code, M.CANNOT)
        self.assertIn("owner", res.message)
        self.assertEqual(self.remote_head("refs/heads/agentrykit/T-1"), "")
        self.assertEqual(self.push(chat=False).code, M.OK)       # the owner's own push-branch

    def test_nothing_to_push(self):
        self.allow()
        self.new()
        res = self.push()
        self.assertEqual(res.code, M.CANNOT)
        self.assertIn("nothing to push", res.message)

    def test_a_ticket_id_is_checked(self):
        self.allow()
        self.assertEqual(self.push("../x").code, M.CANNOT)


# ---------- PR mode: gate as ak-gate, then the candidate goes to the ticket branch; main never moves

GH = """#!/bin/sh
echo "$@" >> "$GH_LOG"
case "$1 $2" in
  "pr view") exit 1 ;;
  "pr create") echo "https://example.invalid/pr/7" ;;
esac
"""


class PrMode(Base):
    def setUp(self):
        super().setUp()
        self.cfg.setdefault("merge", {})["mode"] = "pr"
        bin_dir = self.repo.base / "bin"
        bin_dir.mkdir()
        gh = bin_dir / "gh"
        gh.write_text(GH)
        gh.chmod(gh.stat().st_mode | stat.S_IXUSR)
        self.gh_log = self.repo.base / "gh.log"
        # Only these two keys: a whole-dict patch.dict restored after tearDown would bring back the base's
        # AGENTRYKIT_STATE_DIR (c_helpers restores the env in tearDown, before cleanups) and leak it.
        old = {k: os.environ.get(k) for k in ("PATH", "GH_LOG")}
        os.environ.update(PATH=f"{bin_dir}{os.pathsep}{old['PATH']}", GH_LOG=str(self.gh_log))
        self.addCleanup(lambda: [os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
                                 for k, v in old.items()])

    def test_the_gated_candidate_is_pushed_and_a_pr_opened_main_untouched(self):
        self.allow()
        self.work()
        main0 = self.head("main")
        res = self.land()
        self.assertEqual(res.code, M.OK, res.message)
        self.assertEqual(res.pr_url, "https://example.invalid/pr/7")
        self.assertEqual(self.head("main"), main0)
        self.assertEqual(self.remote_head("main"), main0)
        self.assertEqual(self.remote_head("refs/heads/agentrykit/T-1"), res.head)
        self.assertEqual(self.gate.runs()[0][3], res.head)      # what was pushed is what the gate passed
        self.assertIn("pr create", self.gh_log.read_text())
        self.assertEqual(ownerstate.recorded_main(self.root), main0)

    def test_the_candidate_is_rebased_onto_the_remote_main(self):
        self.allow()
        self.work()
        other = self.repo.base / "other"
        sh(f"git clone -q {self.remote} {other} && git -C {other} config user.email t@example.invalid "
           f"&& git -C {other} config user.name t", self.repo.base)
        self.repo.commit_on(other, "upstream.txt", "u\n")
        sh("git push -q origin main", other)
        upstream = sh("git rev-parse HEAD", other)
        res = self.land()
        self.assertEqual(res.code, M.OK, res.message)
        self.assertEqual(sh(f"git rev-parse {res.head}~1", self.root), upstream)
        self.assertEqual(self.gate.runs()[0][3], res.head)

    def test_refused_while_approvals_push_is_on(self):
        self.work()
        res = self.land()
        self.assertEqual(res.code, M.CANNOT)
        self.assertIn("approvals.push", res.message)
        self.assertEqual(self.gate.calls, [])

    def test_a_red_gate_pushes_nothing(self):
        self.allow()
        self.work(files={"BROKEN": "x\n"})
        res = self.land()
        self.assertEqual(res.code, M.RED, res.message)
        self.assertEqual(self.remote_head("refs/heads/agentrykit/T-1"), "")
        self.assertFalse(self.gh_log.exists())


# ---------- deploy / release: owner's credentials, recorded main only, owner's approval only

class Deploy(Base):
    def setUp(self):
        super().setUp()
        self.out = self.repo.base / "deploy-out"
        self.cfg["commands"]["deploy"] = f'git rev-parse HEAD > {self.out} && pwd >> {self.out}'
        self.cfg["commands"]["release"] = f'echo released > {self.out}'

    def test_deploy_runs_in_a_checkout_of_the_recorded_main(self):
        self.allow("deploy")
        rec = ownerstate.recorded_main(self.root)
        res = SP.deploy(self.root, "deploy", cfg=self.cfg)
        self.assertEqual(res.code, M.OK, res.message)
        sha, cwd = self.out.read_text().split()
        self.assertEqual(sha, rec)
        self.assertNotEqual(Path(cwd), self.root)
        self.assertFalse(Path(cwd).exists())                     # the checkout is gone
        self.assertEqual(len(sh("git worktree list", self.root).splitlines()), 1)

    def test_refused_without_the_owner_approval(self):
        res = SP.deploy(self.root, "deploy", cfg=self.cfg)
        self.assertEqual(res.code, M.CANNOT)
        self.assertIn("approvals.deploy", res.message)
        self.assertFalse(self.out.exists())
        self.allow("deploy", owner=False)                        # the repo file alone is not the owner
        self.assertEqual(SP.deploy(self.root, "deploy", cfg=self.cfg).code, M.CANNOT)
        self.assertFalse(self.out.exists())

    def test_release_reads_its_own_approval(self):
        self.allow("deploy")
        self.assertEqual(SP.deploy(self.root, "release", cfg=self.cfg).code, M.CANNOT)
        self.allow("release")
        self.assertEqual(SP.deploy(self.root, "release", cfg=self.cfg).code, M.OK)
        self.assertEqual(self.out.read_text(), "released\n")

    def test_the_owner_runs_it_on_their_own_word(self):
        res = SP.deploy(self.root, "deploy", cfg=self.cfg, chat=False)
        self.assertEqual(res.code, M.OK, res.message)

    def test_refused_when_main_moved_outside_the_gate(self):
        self.allow("deploy")
        self.repo.commit_on(self.root, "hand.txt", "h\n")
        res = SP.deploy(self.root, "deploy", cfg=self.cfg)
        self.assertEqual(res.code, M.CANNOT)
        self.assertIn("outside the gate", res.message)
        self.assertFalse(self.out.exists())

    def test_an_empty_command_is_forbidden(self):
        self.allow("deploy")
        self.cfg["commands"]["deploy"] = ""
        res = SP.deploy(self.root, "deploy", cfg=self.cfg)
        self.assertEqual(res.code, M.CANNOT)
        self.assertIn("commands.deploy", res.message)
        self.assertEqual(SP.deploy(self.root, "rm", cfg=self.cfg).code, M.CANNOT)

    def test_a_failing_deploy_says_so(self):
        self.allow("deploy")
        self.cfg["commands"]["deploy"] = "echo nope; exit 3"
        res = SP.deploy(self.root, "deploy", cfg=self.cfg)
        self.assertEqual(res.code, M.RED)
        self.assertIn("nope", res.message)


# ---------- akd: push.branch, deploy.request, approvals.read

class Done:
    def __init__(self, code=0, message="ok", head=""):
        self.code, self.message, self.head = code, message, head


class AkdPush(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.store = akd.LaunchStore(self.tmp / "launches")
        self.ref = akd.ProjectRef(key="p", root=self.tmp / "p", state=self.tmp / "p" / "state", top="assistant")
        self.ref.root.mkdir()
        self.table = {1: (0, "1"), 100: (1, "41"), 200: (100, "42"), 110: (1, "51"), 210: (110, "52"),
                      900: (1, "90")}
        self.pushes: list[tuple] = []
        self.deploys: list[tuple] = []
        self.release = threading.Event()

        def pusher(root, ticket, *, chat):
            self.pushes.append((root, ticket, chat))
            return Done(message=f"pushed {ticket}")

        def deployer(root, which, *, chat):
            self.deploys.append((root, which, chat))
            self.release.wait(5)
            return Done(message=f"{which} done")
        self.broker = akd.Broker(store=self.store, owner_uid=OWNER, agent_uid=AGENT, gate_uid=None,
                                 proc_info=self.table.get, projects=lambda t: self.ref, home=lambda: self.tmp,
                                 pusher=pusher, deployer=deployer, jobs_dir=self.tmp / "jobs")

    def launch(self, role="developer", ticket="T-1", entry=100):
        rec = self.store.create(role=role, ticket=ticket, number="4", project="p")
        self.assertTrue(self.ask(entry, AGENT, {"op": "launch.get", "id": rec["id"]})["ok"])
        return rec

    def ask(self, pid, uid, req):
        return json.loads(self.broker.handle_line(akd.Peer(pid=pid, uid=uid),
                                                  json.dumps({"v": 1, **req}).encode()))

    def test_no_op_is_left_for_a_later_ticket(self):
        self.assertEqual(akd.LATER, {})

    def test_a_worker_pushes_its_own_ticket_as_a_chat(self):
        self.launch()
        r = self.ask(200, AGENT, {"op": "push.branch"})
        self.assertTrue(r["ok"], r)
        self.assertEqual((r["code"], r["message"]), (0, "pushed T-1"))
        self.assertEqual(self.pushes, [(self.ref.root, "T-1", True)])
        self.assertIn('"verb": "push.branch"', (self.ref.state / "logs" / "direct-actions.jsonl").read_text())

    def test_a_worker_cannot_push_another_ticket_a_lead_can(self):
        self.launch()
        r = self.ask(200, AGENT, {"op": "push.branch", "ticket": "T-2"})
        self.assertFalse(r["ok"])
        self.launch(role="lead", ticket="", entry=110)
        r = self.ask(210, AGENT, {"op": "push.branch", "ticket": "T-2"})
        self.assertTrue(r["ok"], r)
        self.assertEqual([p[1] for p in self.pushes], ["T-2"])

    def test_owner_unknown_agent_and_home_cannot_push_through_akd(self):
        self.assertIn("unknown agent", self.ask(900, AGENT, {"op": "push.branch", "ticket": "T-1"})["why"])
        self.assertIn("own terminal", self.ask(900, OWNER, {"op": "push.branch", "ticket": "T-1"})["why"])
        self.launch(role="home", ticket="", entry=110)
        self.assertFalse(self.ask(210, AGENT, {"op": "push.branch", "ticket": "T-1"})["ok"])
        self.assertEqual(self.pushes, [])

    def test_only_the_lead_asks_for_a_deploy_and_polls_the_job(self):
        self.launch()
        r = self.ask(200, AGENT, {"op": "deploy.request", "what": "deploy"})
        self.assertFalse(r["ok"])
        self.assertIn("lead", r["why"])
        self.launch(role="lead", ticket="", entry=110)
        self.assertFalse(self.ask(210, AGENT, {"op": "deploy.request", "what": "rm -rf"})["ok"])
        r = self.ask(210, AGENT, {"op": "deploy.request", "what": "release"})
        self.assertTrue(r["ok"], r)
        jid = r["job"]["id"]
        self.release.set()
        for _ in range(200):
            j = self.ask(210, AGENT, {"op": "merge.status", "job": jid})["job"]
            if j["state"] == "done":
                break
            time.sleep(0.02)
        self.assertEqual((j["code"], j["message"]), (0, "release done"))
        self.assertEqual(self.deploys, [(self.ref.root, "release", True)])

    def test_approvals_read_answers_the_effective_approvals_as_the_owner_reads_them(self):
        self.launch()
        with mock.patch.object(SP, "approvals", return_value={"push": False, "deploy": True}) as ap:
            r = self.ask(200, AGENT, {"op": "approvals.read"})
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["approvals"], {"push": False, "deploy": True})
        ap.assert_called_once_with(self.ref.root)
        self.assertFalse(self.ask(900, AGENT, {"op": "approvals.read"})["ok"])


class Clients(unittest.TestCase):
    def test_agent_side_push_branch_asks_akd_without_a_ticket(self):
        sent = []
        with mock.patch.object(akd, "request", lambda req: (sent.append(req),
                                                            {"ok": True, "code": 0, "message": "pushed\x1b[2J"})[1]), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            rc = akd.client_push_branch(None)
        self.assertEqual(rc, 0)
        self.assertEqual(sent, [{"op": "push.branch"}])
        self.assertEqual(out.getvalue().strip(), "pushed")

    def test_cli_as_the_agent_user_goes_to_akd(self):
        with mock.patch.object(akd, "agent_side", return_value=True), \
                mock.patch.object(akd, "client_push_branch", return_value=0) as cp:
            self.assertEqual(SP._cmd_push_branch(mock.Mock(ticket="T-3")), 0)
        cp.assert_called_once_with("T-3")
        with mock.patch.object(akd, "agent_side", return_value=True), \
                mock.patch.object(akd, "client_deploy", return_value=0) as cd:
            self.assertEqual(SP._cmd_deploy(mock.Mock(what="release")), 0)
        cd.assert_called_once_with("release")


if __name__ == "__main__":
    unittest.main()
