"""At login the owner does nothing. `ak home boot` brings back the projects that were up at shutdown, Home with
its main chat resumed and the machine ticker."""
import json
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent))
from test_registry import Base  # noqa: E402

from agentrykit import boot as BT  # noqa: E402
from agentrykit import home_tick as HT  # noqa: E402


class BootTest(Base):
    def setUp(self):
        super().setUp()
        HT.home_dir().mkdir(parents=True, exist_ok=True)

    def overview(self, *projects):
        (HT.home_dir() / "overview.json").write_text(json.dumps({"projects": list(projects)}))

    def p(self, name, watcher=True, paused=False, missing=False):
        return {"key": name, "name": name, "root": f"/r/{name}", "watcher": watcher, "paused": paused,
                "missing": missing}

    def test_only_projects_whose_watcher_ran_come_back(self):
        self.overview(self.p("webshop"), self.p("Atlas"), self.p("chat-relay"), self.p("invoicing", watcher=False),
                      self.p("deploy-bot", watcher=False), self.p("bench", paused=True), self.p("gone", missing=True))
        self.assertEqual([x["name"] for x in BT.was_up()], ["webshop", "Atlas", "chat-relay"])

    def test_no_overview_means_nothing_was_up(self):
        self.assertEqual(BT.was_up(), [])

    def test_boot_starts_those_projects_then_home_then_settles(self):
        self.overview(self.p("webshop"), self.p("invoicing", watcher=False))
        calls = []
        did = BT.boot(up_project=lambda r: calls.append(("up", r)) or "exit 0",
                      home_up=lambda: calls.append(("home",)) or ["created tmux session"],
                      settle=lambda dry: calls.append(("settle", dry)) or [], net=lambda: True,
                      refresh=lambda: "login: ok")
        self.assertEqual(calls, [("up", "/r/webshop"), ("home",), ("settle", False)])
        self.assertIn("webshop: exit 0", did)
        self.assertEqual(did[0], "login: ok")                    # looked at once the network is up, before any chat

    def test_overview_is_read_before_home_starts_the_ticker(self):
        self.overview(self.p("webshop"))
        started = []
        BT.boot(up_project=lambda r: started.append(r) or "exit 0",
                home_up=lambda: self.overview() or [], settle=lambda dry: [], refresh=lambda: "", net=lambda: True)
        self.assertEqual(started, ["/r/webshop"])

    def test_dry_run_starts_nothing(self):
        self.overview(self.p("webshop"))
        boom = lambda *a: self.fail("started something")  # noqa: E731
        did = BT.boot(dry_run=True, up_project=boom, home_up=boom, settle=lambda dry: [] if dry else boom(), net=boom, refresh=boom)
        self.assertTrue(any("would start webshop" in x for x in did))
        self.assertTrue(any("would start Home" in x for x in did))

    def test_a_project_that_fails_to_start_does_not_stop_the_rest(self):
        self.overview(self.p("a"), self.p("b"))

        def up(r):
            if r.endswith("a"):
                raise OSError("no tmux")
            return "exit 0"
        did = BT.boot(up_project=up, home_up=lambda: [], settle=lambda dry: [], refresh=lambda: "", net=lambda: True)
        self.assertIn("b: exit 0", did)
        self.assertTrue(any(x.startswith("a: could not start") for x in did))


class UnitTest(Base):
    def test_unit_runs_boot_once_at_login_and_leaves_the_chats_running(self):
        u = BT.unit_text()
        self.assertIn("-m agentrykit home boot", u)
        self.assertIn("Type=oneshot", u)
        self.assertIn("RemainAfterExit=yes", u)
        self.assertIn("KillMode=process", u)
        self.assertIn("WantedBy=default.target", u)

    def test_install_writes_and_enables_it(self):
        ran = []

        class R:
            returncode, stderr = 0, ""
        with mock.patch.object(BT.sys, "platform", "linux"):
            did = BT.install(self.d / "units", run=lambda a, **k: ran.append(a) or R())
        self.assertTrue((self.d / "units" / BT.UNIT).is_file())
        self.assertEqual(ran, [["systemctl", "--user", "daemon-reload"], ["systemctl", "--user", "enable", BT.UNIT]])
        self.assertEqual(len(did), 3)
