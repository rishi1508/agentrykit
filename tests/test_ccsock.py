"""Which Claude Code chat runs in a tmux pane, read from the sessions Claude Code registers."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agentrykit import ccsock as CS  # noqa: E402


class CcsockTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.tmp = Path(d.name)
        self.sdir = self.tmp / "sessions"
        self.sdir.mkdir()

    def session(self, pid: int, pane: str, name: str = "", started: int = 0):
        (self.sdir / f"{pid}.json").write_text(json.dumps(
            {"pid": pid, "kind": "interactive", "tmux": f"proj:@1.{pane}", "name": name, "startedAt": started}))

    def find(self, pane, alive=lambda pid: True):
        return CS.session_for_pane(pane, self.sdir, pane_id=lambda p: p, alive=alive)

    def test_pane_maps_to_its_live_session_only(self):
        self.session(11, "%5", "five")
        self.session(12, "%50", "fifty")
        self.assertEqual(self.find("%5"), {"pid": 11, "name": "five"})
        self.assertIsNone(self.find("%7"))
        self.assertIsNone(self.find("%5", alive=lambda pid: False))       # a dead chat's leftover file

    def test_the_newest_of_two_sessions_on_one_pane(self):
        self.session(11, "%5", "old", 1)
        self.session(9, "%5", "new", 2)
        self.assertEqual(self.find("%5")["name"], "new")

    def test_a_session_under_another_config_dir_is_found(self):
        """The ticker runs with one CLAUDE_CONFIG_DIR; the chat may run on another."""
        home = self.tmp / "home"
        for d in (".claude", ".claude-x"):
            (home / d / "sessions").mkdir(parents=True)
        other = home / ".claude-x" / "sessions"
        (other / "31.json").write_text(json.dumps({"pid": 31, "tmux": "home:@1.%47", "name": "n"}))
        with mock.patch.object(CS.Path, "home", return_value=home), \
                mock.patch.dict(CS.os.environ, {"CLAUDE_CONFIG_DIR": str(home / ".claude")}):
            self.assertIn(other, CS.sessions_dirs())
            s = CS.session_for_pane("%47", pane_id=lambda p: p, alive=lambda pid: True)
        self.assertEqual(s, {"pid": 31, "name": "n"})


if __name__ == "__main__":
    unittest.main()
