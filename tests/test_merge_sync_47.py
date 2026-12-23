"""The lead keeps merging without the owner, safely.

Commits that came from the shared remote are not "outside the gate" (auto-accept on four conditions, and
`ak merge --sync-remote`). In 47 mode the top chat may accept main, and every use is seen."""
import json
import os
import unittest
from unittest import mock

from agentrykit import channel as CH
from agentrykit import merge, owner, ownerstate, strict
from agentrykit._ccommon import load_config, read_events
from c_helpers import TempRepo, sh

GATE_CFG = '[commands]\ngate = "true"\n[worktree]\ndir = "../wt"\n[channel]\nenabled = true\n'
AGENT_VARS = ("AGENTRYKIT_NAME", "AGENTRYKIT_ROLE", "AGENTRYKIT_TICKET", "CLAUDECODE", "AI_AGENT")
MATE = "GIT_AUTHOR_NAME=mate GIT_AUTHOR_EMAIL=mate@example.invalid GIT_COMMITTER_NAME=mate " \
       "GIT_COMMITTER_EMAIL=mate@example.invalid"


def as_role(role):
    return mock.patch.dict(os.environ, {**{k: "" for k in AGENT_VARS}, "AGENTRYKIT_ROLE": role})


def human():
    return mock.patch.multiple(owner, _tty=lambda s: True, chat_role=lambda env=None: None)


class Base(unittest.TestCase):
    cfg_text = GATE_CFG

    def setUp(self):
        self.r = TempRepo(self.cfg_text)
        self.addCleanup(self.r.cleanup)
        self.root = self.r.root
        self.bare = self.r.base / "remote.git"
        sh(f"git init -q --bare -b main {self.bare}", self.r.base)
        sh(f"git remote add origin {self.bare} && git push -q origin main", self.root)
        self.mate = self.r.base / "mate"
        sh(f"git clone -q {self.bare} {self.mate}", self.r.base)
        sh("git config user.email mate@example.invalid && git config user.name mate"
           " && git config commit.gpgsign false", self.mate)
        self.start = self.main()
        ownerstate.record_main(self.root, self.start)
        self.cfg = load_config(self.root)

    def main(self):
        return sh("git rev-parse main", self.root)

    def mate_commit(self, name="m.txt", text="m\n", push=True):
        (self.mate / name).parent.mkdir(parents=True, exist_ok=True)
        (self.mate / name).write_text(text)
        sh("git add -A && git commit -qm 'mate change'", self.mate)
        if push:
            sh("git push -q origin main", self.mate)

    def pull(self):
        """What a person or a chat does by hand: fetch and fast-forward main to the remote."""
        sh("git fetch -q origin && git merge -q --ff-only origin/main", self.root)

    def events(self, kind):
        return [e for e in read_events(self.root) if e.get("kind") == kind]


class AutoAcceptRemoteTest(Base):
    """9a: main_problem() accepts a moved main by itself only when all four conditions hold."""

    def test_fast_forward_from_the_remote_by_another_author_is_accepted_and_logged(self):
        self.mate_commit()
        self.pull()
        new = self.main()
        self.assertIsNone(merge.main_problem(self.root))
        self.assertEqual(ownerstate.recorded_main(self.root), new)
        ev = self.events("main_synced")[-1]
        self.assertEqual((ev["old"], ev["new"], ev["count"]), (self.start, new, 1))
        self.assertEqual(ev["authors"], ["mate@example.invalid"])
        self.assertEqual(ownerstate.accepted(self.root)[-1]["new"], new)      # the task pane's list

    def test_a_rewrite_still_needs_the_owner(self):
        self.mate_commit()
        self.pull()
        rec = self.main()
        ownerstate.record_main(self.root, rec)
        sh("git commit -q --amend -m 'rewritten' && git push -q -f origin main", self.mate)
        sh("git fetch -q origin && git reset -q --hard origin/main", self.root)   # same as the remote, not a fast-forward
        why = merge.main_problem(self.root)
        self.assertIn("outside the gate", why)
        self.assertEqual(ownerstate.recorded_main(self.root), rec)

    def test_a_commit_not_on_the_remote_refuses(self):
        self.mate_commit()
        self.pull()
        sh(f"{MATE} git commit -q --allow-empty -m 'local only'", self.root)
        self.assertIn("outside the gate", merge.main_problem(self.root))
        self.assertEqual(ownerstate.recorded_main(self.root), self.start)

    def test_a_local_user_commit_the_gate_never_tested_refuses_until_it_was_gated(self):
        (self.root / "x.txt").write_text("x\n")
        sh("git add -A && git commit -qm 'by hand on main' && git push -q origin main", self.root)
        why = merge.main_problem(self.root)
        self.assertIn("outside the gate", why)
        self.assertIn("t@example.invalid", why)
        ownerstate.record_gated(self.root, [merge.patch_id(self.root, self.main())])
        self.assertIsNone(merge.main_problem(self.root))

    def test_a_protected_path_refuses(self):
        self.mate_commit(".claude/settings.json", "{}\n")
        self.pull()
        why = merge.main_problem(self.root)
        self.assertIn(".claude/settings.json", why)
        self.assertEqual(ownerstate.recorded_main(self.root), self.start)

    def test_auto_accept_off_is_todays_behaviour(self):
        with open(self.root / ".agentrykit" / "config.toml", "a") as f:
            f.write("[merge]\nauto_accept_remote = false\n")
        self.mate_commit()
        self.pull()
        self.assertIn("outside the gate", merge.main_problem(self.root))
        self.assertEqual(self.events("main_synced"), [])

    def test_a_gated_merge_records_its_patch_ids(self):
        from agentrykit import worktree
        w = worktree.new(self.root, "T-1", cfg=self.cfg)
        self.r.commit_on(w, "a.txt", "1\n")
        pid = merge.patch_id(self.root, sh("git rev-parse HEAD", w))
        with as_role("developer"):
            self.assertEqual(merge.merge_one(self.root, w, cfg=self.cfg).code, merge.OK)
        self.assertIn(pid, ownerstate.gated(self.root))


class SyncRemoteTest(Base):
    """9a: `ak merge --sync-remote` fast-forwards main to the remote, merge commits kept, and records it."""

    def test_fast_forward_keeps_merge_commits_and_records(self):
        sh("git checkout -q -b side", self.mate)
        self.mate_commit("s.txt", "s\n", push=False)
        sh("git checkout -q main && git merge -q --no-ff side -m 'Merge branch side' && git push -q origin main",
           self.mate)
        with as_role("lead"):
            out = merge.sync_remote(self.root, self.cfg)
        up = sh("git rev-parse origin/main", self.root)
        self.assertEqual(self.main(), up, out)
        self.assertEqual(sh("git rev-list --merges --count main", self.root), "1")
        self.assertEqual(ownerstate.recorded_main(self.root), up)
        self.assertEqual(self.events("main_synced")[-1]["new"], up)

    def test_not_a_fast_forward_changes_nothing(self):
        self.mate_commit()
        sh(f"{MATE} git commit -q --allow-empty -m 'local only'", self.root)
        before = self.main()
        with as_role("lead"), self.assertRaises(merge.GitError) as e:
            merge.sync_remote(self.root, self.cfg)
        self.assertIn("git log origin/main..main", str(e.exception))
        self.assertIn("git log main..origin/main", str(e.exception))
        self.assertEqual(self.main(), before)
        self.assertEqual(ownerstate.recorded_main(self.root), self.start)

    def test_cli_flag(self):
        from agentrykit.cli import build_parser
        self.assertTrue(build_parser().parse_args(["merge", "--sync-remote"]).sync_remote)


class Mode47AcceptTest(Base):
    """In 47 mode the top chat may accept main (every owner verb opens for it); every use is seen."""

    def setUp(self):
        super().setUp()
        sh("git commit -q --allow-empty -m 'owner-approved, outside the gate'", self.root)
        self.new = self.main()

    def on47(self):
        ownerstate.set_mode47(self.root, True)

    def test_lead_in_47_accepts_and_it_is_seen(self):
        self.on47()
        with as_role("lead"):
            msg = merge.accept_main(self.root, self.cfg)
        self.assertIn("accepted", msg)
        self.assertEqual(ownerstate.recorded_main(self.root), self.new)
        ev = self.events("main_accepted")[-1]
        self.assertEqual(ev["by"], "lead chat")
        self.assertEqual(ev["reason"], owner.NO_REASON)                 # logged, never refused for it
        self.assertEqual(ev["commits"], [self.new])
        self.assertEqual((ev["old"], ev["new"], ev["count"]), (self.start, self.new, 1))
        self.assertEqual(ev["authors"], ["t@example.invalid"])
        self.assertIn("paths", ev)
        self.assertEqual(ownerstate.accepted(self.root)[-1]["by"], "lead chat")
        posts = [json.loads(x) for x in (CH.channel_dir(self.root) / CH.LOG).read_text().splitlines()]
        self.assertTrue(any("main accepted by lead chat" in p["body"] for p in posts), posts)

    def test_the_assistant_may_too(self):
        self.on47()
        with as_role("assistant"):
            merge.accept_main(self.root, self.cfg)
        self.assertEqual(ownerstate.recorded_main(self.root), self.new)

    def test_any_chat_accepts_with_or_without_47_logged_with_its_reason(self):
        """A worker, a reviewer, the lead without 47 mode."""
        for i, role in enumerate(("developer", "reviewer", "lead")):
            sh(f"git commit -q --allow-empty -m 'by hand {i}'", self.root)
            with as_role(role), mock.patch.dict(os.environ, {"AGENTRYKIT_NAME": f"acme {role}"}):
                merge.accept_main(self.root, self.cfg, reason=f"checked {i}")
            self.assertEqual(ownerstate.recorded_main(self.root), self.main())
            ev = self.events("main_accepted")[-1]
            self.assertEqual((ev["by"], ev["reason"]), (f"acme {role} ({role} chat)", f"checked {i}"))

    def test_strict_non_owner_uid_refuses_even_in_47(self):
        self.on47()
        with as_role("lead"), mock.patch.object(strict, "is_owner", return_value=False), \
                self.assertRaises(merge.GitError):
            merge.accept_main(self.root, self.cfg)

    def test_a_protected_path_is_accepted_in_47_and_seen(self):
        """In 47 mode nothing blocks the top chat."""
        self.on47()
        (self.root / "CLAUDE.md").write_text("steer\n")
        sh("git add -A && git commit -qm 'steer every chat'", self.root)
        with as_role("lead"):
            merge.accept_main(self.root, self.cfg)
        self.assertEqual(ownerstate.recorded_main(self.root), self.main())
        self.assertIn("CLAUDE.md", self.events("main_accepted")[-1]["paths"])

    def test_a_rewrite_is_refused_even_in_47(self):
        """Only a forward move is accepted; a rewrite stays where it was."""
        self.on47()
        sh("git reset -q --hard HEAD~1 && git commit -q --allow-empty -m 'other history'", self.root)
        ownerstate.record_main(self.root, self.new)
        with as_role("lead"), self.assertRaises(merge.GitError) as e:
            merge.accept_main(self.root, self.cfg)
        self.assertIn("does not descend", str(e.exception))
        self.assertEqual(ownerstate.recorded_main(self.root), self.new)
        self.assertFalse(self.events("main_accepted"))
        ownerstate.set_mode47(self.root, False)       # refused for every chat and the owner alike
        for ctx in (as_role("developer"), human()):
            with ctx, self.assertRaises(merge.GitError):
                merge.accept_main(self.root, self.cfg, reason="please")
        self.assertEqual(ownerstate.recorded_main(self.root), self.new)
        self.assertFalse(self.events("main_accepted"))

    def test_every_owner_verb_opens_in_47_but_turning_47_on(self):
        self.on47()
        with as_role("lead"):
            for what in ("ak answer", "ak merge --train", "ak strict on", "ak config set channel.enabled"):
                self.assertIsNone(owner.refusal(what, root=self.root), what)
            self.assertIn("even in 47 mode", owner.mode47_on_refusal(self.root))
            from agentrykit import config as C
            with mock.patch.dict(os.environ, {"AGENTRYKIT_ROOT": str(self.root)}):
                with self.assertRaises(C.ConfigError) as e:
                    C.set_key(self.root, "launch.mode47", "true")
                self.assertIn("even in 47 mode", str(e.exception))
        with as_role("developer"):
            self.assertIsNone(owner.refusal("ak answer", root=self.root))          # any chat
            self.assertIn("even in 47 mode", owner.mode47_on_refusal(self.root))
            self.assertIn("only the assistant or lead", owner.owner_only("ak strict on", root=self.root))

    def test_the_owners_own_accept_clears_the_pane_list(self):
        self.on47()
        with as_role("lead"):
            merge.accept_main(self.root, self.cfg)
        self.assertTrue(ownerstate.accepted(self.root))
        with human():
            merge.accept_main(self.root, self.cfg)
        self.assertEqual(ownerstate.accepted(self.root), [])


class TrustIn47Test(Base):
    """In 47 mode the top chat may also approve a changed gate
    (`ak trust --yes`); every use is logged, posted and listed for the owner, like a 47-mode accept."""

    def setUp(self):
        super().setUp()
        from agentrykit import trust
        self.trust = trust
        (self.root / ".agentrykit" / "config.toml").write_text(GATE_CFG.replace('"true"', '"sh gate.sh"'))
        self.cfg = load_config(self.root)
        env = mock.patch.dict(os.environ)       # put AGENTRYKIT_TRUST back for the tests after this one
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("AGENTRYKIT_TRUST", None)

    def run_trust(self, reason=""):
        import argparse
        with mock.patch.dict(os.environ, {"AGENTRYKIT_ROOT": str(self.root)}), \
                mock.patch("os.getcwd", return_value=str(self.root)):
            return self.trust._cmd(argparse.Namespace(show=False, yes=True, reason=reason))

    def test_lead_in_47_approves_and_it_is_seen(self):
        self.assertTrue(self.trust.untrusted(self.root, self.cfg))
        ownerstate.set_mode47(self.root, True)
        with as_role("lead"):
            self.assertEqual(self.run_trust(), 0)
        self.assertFalse(self.trust.untrusted(self.root, self.cfg))
        ev = self.events("trust_approved")[-1]
        self.assertEqual(ev["by"], "lead chat")
        self.assertIn("commands.gate", ev["commands"])
        self.assertEqual(ownerstate.accepted(self.root)[-1]["kind"], "trust_approved")
        from agentrykit import boardpane
        self.assertIn("approved commands.gate", boardpane.accepted_lines(self.root)[-1])
        posts = [json.loads(x) for x in (CH.channel_dir(self.root) / CH.LOG).read_text().splitlines()]
        self.assertTrue(any("approved by lead chat" in p["body"] for p in posts), posts)

    def test_any_chat_approves_with_its_reason_only_strict_refuses(self):
        with as_role("lead"), mock.patch.object(strict, "is_owner", return_value=False):
            self.assertEqual(self.run_trust(), 2)
        self.assertTrue(self.trust.untrusted(self.root, self.cfg))
        self.assertFalse(self.events("trust_approved"))
        with as_role("developer"):                  # a worker, 47 mode off
            self.assertEqual(self.run_trust(reason="the gate script moved"), 0)
        self.assertFalse(self.trust.untrusted(self.root, self.cfg))
        ev = self.events("trust_approved")[-1]
        self.assertEqual((ev["by"], ev["reason"]), ("developer chat", "the gate script moved"))
        self.assertEqual(ev["hashes"]["commands.gate"], self.trust._hash("sh gate.sh"))


class PaneTest(Base):
    def test_the_task_pane_lists_what_was_accepted_for_the_owner(self):
        from agentrykit import boardpane
        self.mate_commit()
        self.pull()
        merge.main_problem(self.root)
        rows = boardpane.accepted_lines(self.root)
        self.assertEqual(len(rows), 1)
        self.assertIn("remote sync", rows[0])
        self.assertIn("mate@example.invalid", rows[0])
        out = boardpane.frame([], width=80, height=20, accepted=rows)
        self.assertTrue(any("Accepted for you (1)" in x for x in out), out)


if __name__ == "__main__":
    unittest.main()
