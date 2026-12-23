"""claude.ai connectors reach kit chats by default; sending through them is the owner's call."""
import json
import subprocess
import sys
import tempfile
import tracemalloc
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import connectors as K
from agentrykit import guard as G
from agentrykit import launch as L
from agentrykit import share


def delta(**kw):
    return json.dumps({"type": "attachment", "attachment": {"type": "deferred_tools_delta", **kw}}) + "\n"


class Loaded(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_reads_signed_in_connectors_from_the_transcript(self):
        t = self.dir / "s.jsonl"
        t.write_text(json.dumps({"type": "user"}) + "\n" + delta(addedNames=[
            "Monitor", "mcp__claude_ai_Slack__slack_send_message", "mcp__claude_ai_Gmail__search_threads",
            "mcp__claude_ai_Google_Calendar__list_events", "mcp__claude_ai_Figma__authenticate",
            "mcp__claude_ai_Figma__complete_authentication", "mcp__claude-in-chrome__navigate"])
            + delta(surfacedNames=["mcp__claude_ai_Claude_Docs__batch"], removedNames=["mcp__claude_ai_Gmail__search_threads"]))
        self.assertEqual(K.loaded(t), ["Claude Docs", "Google Calendar", "Slack"])   # Figma: sign-in only

    def test_unknown_until_the_chat_records_its_tools(self):
        t = self.dir / "s.jsonl"
        t.write_text(json.dumps({"type": "user"}) + "\n")
        self.assertIsNone(K.loaded(t))
        self.assertIsNone(K.loaded(self.dir / "missing.jsonl"))
        self.assertEqual(K.loaded(self.write(delta(addedNames=["Monitor"]))), [])

    def test_a_long_transcript_is_read_a_line_at_a_time_and_only_once(self):
        t = self.write(delta(addedNames=["mcp__claude_ai_Slack__a"])
                       + (json.dumps({"type": "user", "x": "y" * 1000}) + "\n") * 20000)
        half = delta(addedNames=["mcp__claude_ai_Gmail__b"])
        with t.open("a") as f:
            f.write(half[:50])
        tracemalloc.start()
        try:
            self.assertEqual(K.loaded(t), ["Slack"])
            self.assertLess(tracemalloc.get_traced_memory()[1], 2_000_000)      # of 20 MB
        finally:
            tracemalloc.stop()
        with t.open("a") as f:
            f.write(half[50:])
        self.assertEqual(K.loaded(t), ["Gmail", "Slack"])                       # the half line, once it is whole

    def write(self, text):
        t = self.dir / "x.jsonl"
        t.write_text(text)
        return t

    def test_report_finds_each_chats_transcript(self):
        state, acc = self.dir / "state", self.dir / "acc"
        sid = share.chat_id(state, "developer:T-3")
        p = acc / "projects" / "-wt-T-3" / f"{sid}.jsonl"
        p.parent.mkdir(parents=True)
        p.write_text(delta(addedNames=["mcp__claude_ai_Slack__slack_read_channel"]))
        cfg = {"project": {"name": "acme"}, "claude": {"config_dir": str(acc)},
               "roles": {"developer": {}, "assistant": {}, "reviewer": {"connectors": False}}}
        rows = L.SEP.join(["developer", "T-3", str(acc), "claude"]) + "\n" + \
            L.SEP.join(["", "", "", "/usr/bin/python3 -m agentrykit launch assistant --here"]) + "\n" + \
            L.SEP.join(["reviewer", "T-4", str(acc), "claude"]) + "\n" + \
            L.SEP.join(["", "", "", "/usr/bin/python3 -m agentrykit statustab"]) + "\n"
        with mock.patch.object(L, "has_session", return_value=True), \
                mock.patch.object(L, "tmux", return_value=rows):
            got = K.report(cfg, state)
        self.assertEqual(got, [("Developer · T-3", ["Slack"]), ("Assistant", None), ("Reviewer · T-4", [])])


class Guard(unittest.TestCase):
    POLICY = {"approvals": {"messages": True}}

    def test_sending_is_the_owners_call_reading_and_drafts_are_not(self):
        blocked = ["mcp__claude_ai_Slack__slack_send_message", "mcp__claude_ai_Slack__slack_schedule_message",
                   "mcp__claude_ai_Gmail__send_message", "mcp__claude_ai_Gmail__reply", "mcp__claude_ai_Gmail__forward",
                   "mcp__claude_ai_Google_Calendar__create_event", "mcp__claude_ai_Google_Calendar__respond_to_event",
                   "mcp__claude_ai_Google_Drive__share_file", "mcp__claude_ai_Atlassian__addCommentToJiraIssue"]
        open_ = ["mcp__claude_ai_Slack__slack_read_channel", "mcp__claude_ai_Slack__slack_search_public",
                 "mcp__claude_ai_Slack__slack_send_message_draft", "mcp__claude_ai_Gmail__create_draft",
                 "mcp__claude_ai_Gmail__search_threads", "mcp__claude_ai_Google_Calendar__list_events",
                 "mcp__claude_ai_Google_Drive__read_file_content"]
        for t in blocked:
            self.assertIn("approvals.messages", G.decide({"tool_name": t, "tool_input": {}, "cwd": "/"}, self.POLICY), t)
        for t in open_:
            self.assertIsNone(G.decide({"tool_name": t, "tool_input": {}, "cwd": "/"}, self.POLICY), t)
        self.assertIsNone(G.check_mcp(blocked[0], {"approvals": {"messages": False}}))

    def test_the_hook_sees_mcp_calls(self):
        self.assertIn("mcp__.*", json.loads(G.launch_settings())["hooks"]["PreToolUse"][0]["matcher"])


class ConfigKeys(unittest.TestCase):
    def test_config_keys_documents_the_opt_out(self):
        kit = str(Path(__file__).resolve().parent.parent)
        r = subprocess.run([sys.executable, "-m", "agentrykit", "config", "keys"], capture_output=True, text=True,
                           cwd=kit, env={"PATH": "/usr/bin:/bin", "PYTHONPATH": kit, "HOME": tempfile.gettempdir()})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("roles.<name>.connectors", r.stdout)
        self.assertIn("approvals.messages", r.stdout)


if __name__ == "__main__":
    unittest.main()
