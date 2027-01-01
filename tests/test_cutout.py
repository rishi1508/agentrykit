"""Long shell output reaches a worker chat shortened and says so; a cold, handed-over chat starts fresh."""
import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_fullchat as FC  # noqa: E402

from agentrykit import cutout as C  # noqa: E402
from agentrykit import launch as L  # noqa: E402
from agentrykit import projects as PJ  # noqa: E402
from agentrykit import registry as R  # noqa: E402
from agentrykit import share as S  # noqa: E402

T0, Base = FC.T0, FC.StopTest.__bases__[0]     # that module drops the name so it is not collected
LONG = "".join(f"line {i}\n" for i in range(3000))       # 28,890 characters


class CutTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.d = Path(d.name)

    def run_hook(self, out=LONG, command="cat big.txt", env=None, tool="Bash", response=None, **more):
        d = {"tool_name": tool, "tool_use_id": "toolu_1", "transcript_path": str(self.d / "chat.jsonl"),
             "tool_input": {"command": command}, "tool_response": {"stdout": out, "stderr": "", "interrupted": False, **(response or {})},
             **more}
        r = subprocess.run([sys.executable, "-I", C.__file__], input=json.dumps(d), capture_output=True, text=True,
                           env={**os.environ, "AGENTRYKIT_OUTPUT_LIMIT": "10000", "AGENTRYKIT_FULL_DIFFS": "", **(env or {})})
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        return json.loads(r.stdout)["hookSpecificOutput"]["updatedToolOutput"] if r.stdout else None

    def test_beginning_end_length_and_file(self):
        new = self.run_hook()
        s = new["stdout"]
        self.assertTrue(s.startswith("line 0\n") and s.endswith("line 2999\n"))
        self.assertLess(len(s), 10_400)
        self.assertIn(f"OUTPUT CUT by the kit: {len(LONG):,} characters in all", s)
        full = self.d / "chat" / "tool-results" / "full-toolu_1.txt"
        self.assertIn(str(full), s)
        self.assertEqual(full.read_text(), LONG)
        self.assertEqual(full.stat().st_mode & 0o777, 0o600)
        self.assertEqual(new["interrupted"], False)

    def test_over_claude_codes_own_limit_the_end_comes_from_its_file(self):
        f = self.d / "own.txt"
        f.write_text(LONG * 3 + "the very end\n")
        new = self.run_hook(out=LONG, response={"persistedOutputPath": str(f), "persistedOutputSize": 9})
        self.assertTrue(new["stdout"].endswith("the very end\n"))
        self.assertIn(str(f), new["stdout"])
        self.assertNotIn("persistedOutputPath", new)
        self.assertFalse((self.d / "chat").exists())

    def test_short_output_other_tools_and_limit_off_stay(self):
        self.assertIsNone(self.run_hook(out="x" * 10_000))
        self.assertIsNone(self.run_hook(tool="Read"))
        self.assertIsNone(self.run_hook(env={"AGENTRYKIT_OUTPUT_LIMIT": "0"}))

    def test_a_reader_gets_diffs_whole(self):
        for c in ("git diff main...HEAD", "git -C x show abc", "cat fix.patch", "cd a && git log -p", "diff a b"):
            self.assertIsNone(self.run_hook(command=c, agent_id="a1"), c)
            self.assertIsNone(self.run_hook(command=c, env={"AGENTRYKIT_FULL_DIFFS": "1"}), c)
            self.assertIsNotNone(self.run_hook(command=c), c)
        self.assertIsNotNone(self.run_hook(agent_id="a1"))

    def test_any_trouble_leaves_the_output(self):
        self.assertIsNone(self.run_hook(response={"persistedOutputPath": str(self.d / "gone")}))

    def test_which_tickets_review(self):
        for role, title in (("reviewer", "x"), ("developer", "Second read of the sync"), ("developer", "Privacy page"),
                            ("developer", "Deletion of an account"), ("qa", "x")):
            self.assertTrue(C.full_diffs(role, title), title)
        self.assertFalse(C.full_diffs("developer", "Home with all its pages"))


class FreshAfterStandingTest(Base):
    def args(self, moved, hours=2.0):
        with mock.patch.object(S.time, "time", return_value=(T0 + dt.timedelta(hours=hours)).timestamp()):
            return S.session_args(self.state, {}, "developer", self.tid, self.wt, dict(os.environ), moved)[0]

    def handover(self, text="requeued: handover: branch x, next y", sec=60):
        with self.board.lock():
            t = self.board.get(self.tid)
            t["notes"].append({"at": (T0 + dt.timedelta(seconds=sec)).isoformat(), "by": "dev", "text": text})
            self.board._write(t)

    def test_cold_big_and_handed_over_starts_fresh(self):
        self.reply(tokens=150_000)
        self.handover()
        moved = []
        self.assertEqual(self.args(moved), "--session-id")
        self.assertEqual(moved, [str(self.f), "stood for over an hour after its handover"])

    def test_else_it_is_resumed(self):
        self.reply(tokens=150_000)
        self.assertEqual(self.args([]), "--resume")             # no handover
        self.handover("CHECKPOINT: old", sec=-7200)
        self.assertEqual(self.args([]), "--resume")             # an old one
        self.handover()
        self.assertEqual(self.args([], hours=.5), "--resume")   # still warm

    def test_a_small_chat_is_resumed(self):
        self.reply(tokens=40_000)
        self.handover()
        self.assertEqual(self.args([]), "--resume")

    def test_a_pause_over_an_hour_asks_for_a_handover(self):
        from agentrykit import watcher as W
        say = self.patch(W, "type_message", return_value="")
        p = R.load()[0]
        soon, late = ((dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=m)).isoformat() for m in (40, 90))
        self.assertEqual(PJ._ask_handover(p, soon), [])
        say.assert_not_called()
        self.assertEqual(PJ._ask_handover(p, late), [self.tid])
        self.assertIn("ak board requeue", say.call_args.args[1])

    def test_only_worker_chats_get_the_hook(self):
        from agentrykit import guard as G
        flags = ["--dangerously-skip-permissions", "--settings", G.launch_settings()]
        acct = os.environ["CLAUDE_CONFIG_DIR"]
        cfg = {"roles": {"developer": {}, "lead": {"kind": "solo"}}}
        with mock.patch.object(L, "permission_flags", return_value=flags), \
                mock.patch.object(L, "chat_account", return_value=acct):
            argv, env = L.build_command(self.root, cfg, self.state, "developer", ticket=self.tid, cwd=self.wt, account=acct)
            hooks = json.loads(argv[argv.index("--settings") + 1])["hooks"]
            self.assertIn("cutout.py", hooks["PostToolUse"][0]["hooks"][0]["command"])
            self.assertIn("PreToolUse", hooks)
            self.assertEqual((env["AGENTRYKIT_OUTPUT_LIMIT"], env["AGENTRYKIT_FULL_DIFFS"]), ("10000", ""))
            argv, env = L.build_command(self.root, cfg, self.state, "lead", account=acct)
            self.assertNotIn("PostToolUse", json.loads(argv[argv.index("--settings") + 1])["hooks"])
            self.assertNotIn("AGENTRYKIT_OUTPUT_LIMIT", env)


del Base


if __name__ == "__main__":
    unittest.main()
