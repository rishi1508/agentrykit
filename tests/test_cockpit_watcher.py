"""Every way a cockpit opens (ak cockpit up, bare `ak`, Home, the ticker's start) starts the project's watcher:
without it nothing is dispatched and a chat that died stays down."""
import os
import unittest
from unittest import mock

from agentrykit import board as B
from agentrykit import cockpit
from agentrykit import watcher
from c_helpers import TempRepo


class CockpitStartsWatcherTest(unittest.TestCase):
    def setUp(self):
        self.r = TempRepo('[lead]\nmode = "none"\n[roles.developer]\n')
        self.cfg = B.kit_config(self.r.root)

    def tearDown(self):
        self.r.cleanup()

    def up(self, pid):
        # no pane programs: the Status tab's pane is its own process (conftest's /usage stub does not reach it) and
        # ran a real `claude` in the temp account while TempRepo cleaned up; board and role tabs alike
        with mock.patch.dict(os.environ), mock.patch.object(watcher, "running_pid", return_value=pid), \
                mock.patch.object(cockpit, "_board_pane"), \
                mock.patch.object(cockpit.L, "ensure_status_window", return_value=False), \
                mock.patch.object(cockpit.CB, "ensure_role_tabs", return_value=[]), \
                mock.patch.object(watcher, "start", return_value="started the watcher (pid 9)") as start:
            os.environ.pop("AGENTRYKIT_NO_AUTOWATCH", None)
            did = cockpit.up(self.r.root, self.cfg)
        return did, start

    def test_opening_the_cockpit_starts_a_missing_watcher(self):
        did, start = self.up(None)
        start.assert_called_once_with(self.r.root)
        self.assertIn("started the watcher (pid 9)", did)

    def test_a_running_watcher_is_left_alone(self):
        did, start = self.up(1234)
        start.assert_not_called()


if __name__ == "__main__":
    unittest.main()
