"""A role's or ticket's own chat: one id, resumed by it after a restart, never open twice."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import board as B
from agentrykit import launch as L
from agentrykit import share as S

SID = "11111111-2222-4333-8444-555555555555"


def cfg(**over):
    from agentrykit import config as C
    d = C.default_tree()
    d["project"]["name"] = "acme-app"
    return B.normalise(B._merge(d, over))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(os.path.realpath(self.tmp.name))
        self.root, self.state, self.a = t / "repo", t / "state", t / "acct"
        for d in (self.root, self.a):
            d.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def chat(self, acct, text="hello\n", mtime=None, sid=SID, cwd=None):
        f = S.transcript(acct, cwd or self.root, sid)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)
        if mtime:
            os.utime(f, (mtime, mtime))
        return f

    def session(self, acct, pid, sid=SID):
        d = acct / "sessions"
        d.mkdir(exist_ok=True)
        (d / f"{pid}.json").write_text(json.dumps({"pid": pid, "sessionId": sid}))


class FileNameTest(Base):
    def test_project_dir_is_claudes_name_for_the_cwd(self):
        self.assertEqual(S.project_dir("/home/u/my.app_x"), "-home-u-my-app-x")


class OpenElsewhereTest(Base):
    def test_dead_pid_other_chat_and_reused_pid_do_not_count(self):
        self.session(self.a, 2 ** 22 + 12345)                 # above pid_max: no such process
        self.session(self.a, os.getpid(), sid="another")
        self.assertIsNone(S.open_elsewhere([self.a], SID, is_claude=lambda pid: True))
        self.session(self.a, os.getpid())                     # alive, but it is this test, not a claude
        self.assertIsNone(S.open_elsewhere([self.a], SID))
        self.assertEqual(S.open_elsewhere([self.a], SID, is_claude=lambda pid: True), (os.getpid(), self.a))

    def test_garbage_session_file_is_skipped(self):
        (self.a / "sessions").mkdir()
        (self.a / "sessions" / "x.json").write_text("{not json")
        self.assertIsNone(S.open_elsewhere([self.a], SID))


class ChatIdTest(Base):
    def test_one_id_per_key_kept_across_calls(self):
        one = S.chat_id(self.state, "lead")
        self.assertRegex(one, r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
        self.assertEqual(S.chat_id(self.state, "lead"), one)
        self.assertNotEqual(S.chat_id(self.state, "developer:T-3"), one)
        self.assertNotEqual(S.chat_id(self.state, "developer:T-4"), S.chat_id(self.state, "developer:T-3"))


class LaunchTest(Base):
    def build(self, role="lead", c=None, **kw):
        env = {"PATH": "/usr/bin", "HOME": str(self.a.parent), "CLAUDE_CONFIG_DIR": "/x"}
        c = c or cfg(claude={"config_dir": str(self.a)})
        return L.build_command(self.root, c, self.state, role, base_env=env, chat=True, **kw)[0]

    def test_default_build_has_no_session_flags(self):
        argv, _ = L.build_command(self.root, cfg(claude={"config_dir": str(self.a)}), self.state, "lead",
                                 base_env={"PATH": "/usr/bin", "HOME": "/h"})
        self.assertNotIn("--session-id", argv)
        self.assertNotIn("--resume", argv)

    def test_worker_resumes_its_ticket_chat_on_requeue_in_its_worktree(self):
        wt = self.root.parent / "wt-T-3"
        wt.mkdir()
        argv = self.build(role="developer", ticket="T-3", cwd=wt, message="PACKET")
        sid = argv[argv.index("--session-id") + 1]
        other = self.build(role="developer", ticket="T-4", cwd=wt, message="PACKET")
        self.assertNotEqual(other[other.index("--session-id") + 1], sid)
        self.chat(self.a, sid=sid, cwd=wt)
        argv = self.build(role="developer", ticket="T-3", cwd=wt, message="PACKET")
        self.assertEqual(argv[argv.index("--resume") + 1], sid)
        self.assertEqual(argv[-1], "PACKET")

    def test_lead_resumes_its_chat_after_a_restart(self):
        argv = self.build()
        sid = argv[argv.index("--session-id") + 1]
        self.assertNotIn("--resume", argv)
        self.assertEqual(self.build(), argv)                  # nothing written yet: same id again
        self.chat(self.a, sid=sid)                            # claude wrote the chat
        argv = self.build()
        self.assertEqual(argv[argv.index("--resume") + 1], sid)
        self.assertNotIn("--session-id", argv)
        self.assertTrue(argv[-1].startswith("You are acme-app Lead"))   # the first message still comes last

    def test_a_retired_chat_is_named_in_the_next_first_message(self):
        """new_chat: the successor's first start names the old transcript."""
        sid = S.chat_id(self.state, "lead")
        old = self.chat(self.a, sid=sid)
        fresh = S.new_chat(self.state, "lead")
        argv = self.build()
        self.assertEqual(argv[argv.index("--session-id") + 1], fresh)
        self.assertIn(str(old), argv[-1])
        self.chat(self.a, sid=fresh)
        argv = self.build()
        self.assertEqual(argv[argv.index("--resume") + 1], fresh)
        self.assertNotIn(str(old), argv[-1])

    def test_refuses_a_second_live_copy(self):
        argv = self.build()
        sid = argv[argv.index("--session-id") + 1]
        self.chat(self.a, sid=sid)
        self.session(self.a, os.getpid(), sid=sid)
        with mock.patch.object(S, "_is_claude", lambda pid: True), self.assertRaisesRegex(L.LaunchError, "already open"):
            self.build()

    def test_no_login_chosen_refuses_the_start(self):
        env = {"PATH": "/usr/bin", "HOME": str(self.a.parent), "CLAUDE_CONFIG_DIR": str(self.a)}
        with self.assertRaisesRegex(L.LaunchError, "no Claude"):
            L.build_command(self.root, cfg(), self.state, "lead", base_env=env, chat=True)

    def test_switched_off(self):
        argv = self.build(c=cfg(launch={"resume_chats": False}, claude={"config_dir": str(self.a)}))
        self.assertNotIn("--session-id", argv)
        self.assertNotIn("--resume", argv)


if __name__ == "__main__":
    unittest.main()
