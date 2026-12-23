"""With guard.lead_releases a worker pushes only main and touches no CI pipeline, even in 47 mode;
each attempt is logged and told to the top chat."""
import io
import json
import os
import unittest

from agentrykit import guard, ownerstate
from c_helpers import TempRepo

CONFIG = '[project]\nmain_branch = "webshop-trunk"\n[guard]\nlead_releases = true\nforce_push_refs = ["scratch-check"]\n'
BLOCKED = (
    "git push origin release", "git push origin webshop-trunk:release/2026.12", "git push", "git push origin",
    "git push origin HEAD", "git push -u origin agentrykit/T-1321", "git push origin v1.2.0", "git push --tags origin",
    "git push --all origin", "git push origin webshop-trunk release", "cd x && git push origin release",
    "bash -c 'git push origin release'", "git -C /x push origin HEAD:refs/heads/release",
    "glab ci run -b release", "glab ci retry 123", "glab ci cancel 99", "glab pipeline run", "glab ci trigger 5",
    "glab api -X POST projects/42/pipeline?ref=release",
    "curl -X POST https://gitlab.example/api/v4/projects/42/pipelines/9/cancel",
    "curl -s --request POST https://gitlab.example/api/v4/projects/42/jobs/77/play",
    "curl -F token=x -F ref=release https://gitlab.example/api/v4/projects/42/trigger/pipeline",
    "gh workflow run deploy.yml", "gh run rerun 12", "gh run cancel 12",
    "gh api repos/o/r/actions/workflows/deploy.yml/dispatches -f ref=main",
)
ALLOWED = (
    "git push origin webshop-trunk", "git push origin HEAD:webshop-trunk", "git push origin refs/heads/webshop-trunk",
    "git push --force origin scratch-check", "git status", "glab ci list", "glab ci view 12", "glab ci status",
    "glab api projects/42/pipelines", "gh run list", "gh run view 12", "ak merge", "cat docs/pipeline",
    "git commit -m 'never git push origin release'",
)


class LeadReleasesTest(unittest.TestCase):
    def setUp(self):
        self.r = TempRepo(CONFIG)
        self.root = self.r.root
        os.environ["AGENTRYKIT_ROLE"] = "developer"
        os.environ["AGENTRYKIT_TICKET"] = "T-1321"
        os.environ.pop("AGENTRYKIT_47", None)
        ownerstate.set_mode47(None, True)                   # the rail must hold in 47 mode too

    def tearDown(self):
        for k in ("AGENTRYKIT_ROLE", "AGENTRYKIT_TICKET"):
            os.environ.pop(k, None)
        self.r.cleanup()

    def decide(self, cmd, policy=None, tool="Bash"):
        inp = {"command": cmd} if tool == "Bash" else {}
        return guard.decide({"tool_name": tool, "cwd": str(self.root), "tool_input": inp}, policy)

    def test_worker_in_47_mode_blocked(self):
        self.assertTrue(guard.load_policy(self.root)["mode47"])
        for cmd in BLOCKED:
            why = self.decide(cmd)
            self.assertTrue(why and why.startswith(guard.RELEASE_RAIL), cmd)
        self.assertIn("'release'", self.decide("git push origin release"))

    def test_main_and_reads_open(self):
        for cmd in ALLOWED:
            self.assertIsNone(self.decide(cmd), cmd)

    def test_ci_connector_tools(self):
        self.assertTrue(self.decide("", tool="mcp__plugin_acme_gitlab__retry_job"))
        self.assertTrue(self.decide("", tool="mcp__gitlab__create_pipeline"))
        for t in ("mcp__plugin_acme_gitlab__list_pipelines", "mcp__plugin_acme_gitlab__get_pipeline",
                  "mcp__plugin_acme_gitlab__job_log", "mcp__plugin_acme_gitlab__create_merge_request"):
            self.assertIsNone(self.decide("", tool=t), t)

    def test_also_outside_47_mode(self):
        policy = {**guard.load_policy(self.root), "mode47": False,
                  "approvals": {**guard.load_policy(self.root)["approvals"], "push": False}}
        self.assertTrue(self.decide("git push origin release", policy).startswith(guard.RELEASE_RAIL))
        self.assertTrue(self.decide("glab ci run", policy).startswith(guard.RELEASE_RAIL))

    def test_lead_and_assistant_and_projects_without_the_key_untouched(self):
        for role in ("lead", "assistant"):
            os.environ["AGENTRYKIT_ROLE"] = role
            self.assertIsNone(self.decide("git push origin release"), role)
            self.assertIsNone(self.decide("glab ci run"), role)
        os.environ["AGENTRYKIT_ROLE"] = "developer"
        policy = {**guard.load_policy(self.root), "lead_releases": False}
        self.assertIsNone(self.decide("git push origin release", policy))
        self.assertIsNone(self.decide("glab ci run", policy))

    def test_hook_blocks_logs_and_tells_the_top_chat(self):
        ev = {"tool_name": "Bash", "cwd": str(self.root), "tool_input": {"command": "git push origin release"}}
        err = io.StringIO()
        old, guard.sys.stderr = guard.sys.stderr, err
        try:
            rc = guard.hook_main(io.StringIO(json.dumps(ev)))
        finally:
            guard.sys.stderr = old
        self.assertEqual(rc, 2)
        self.assertIn("guard.lead_releases", err.getvalue())
        events = [json.loads(x) for x in (self.r.state / "events.jsonl").read_text().splitlines()]
        hit = [e for e in events if e["kind"] == "guard.release_blocked"]
        self.assertEqual(len(hit), 1)
        self.assertEqual((hit[0]["ticket"], hit[0]["what"]), ("T-1321", "git push origin release"))
        posts = [json.loads(x) for x in (self.r.state / "channel" / "channel.jsonl").read_text().splitlines()]
        self.assertEqual(len(posts), 1)
        self.assertTrue(posts[0]["urgent"])
        self.assertIn("T-1321", posts[0]["body"])
        self.assertEqual(posts[0]["to"], [guard.load_policy(self.root)["top_role"]])

    def test_hook_allows_a_main_push_without_alerting(self):
        ev = {"tool_name": "Bash", "cwd": str(self.root), "tool_input": {"command": "git push origin webshop-trunk"}}
        self.assertEqual(guard.hook_main(io.StringIO(json.dumps(ev))), 0)
        self.assertFalse((self.r.state / "events.jsonl").exists())


if __name__ == "__main__":
    unittest.main()
