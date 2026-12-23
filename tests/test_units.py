"""The systemd units ak writes: chats started by the service find their programs and outlive it."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import home_tick as HT
from agentrykit import watcher as W


def _keys(text: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for line in text.splitlines():
        if "=" in line and not line.startswith("["):
            k, v = line.split("=", 1)
            out.setdefault(k, []).append(v)
    return out


class UnitTextTest(unittest.TestCase):
    def setUp(self):
        self.root = Path("/srv/acme-app")
        self.texts = {"home": HT.unit_text(), "watch": W.unit_text(self.root)}

    def test_the_unit_carries_the_path_of_the_shell_that_wrote_it(self):
        with mock.patch.dict(os.environ, {"PATH": "/opt/my tools/bin:/usr/bin"}):
            for name, text in {"home": HT.unit_text(), "watch": W.unit_text(self.root)}.items():
                self.assertIn('"PATH=/opt/my tools/bin:/usr/bin"', _keys(text)["Environment"], name)

    def test_the_unit_carries_the_tmux_and_state_folders_when_set(self):
        # without them the service talks to another tmux server and another state folder.
        with mock.patch.dict(os.environ, {"TMUX_TMPDIR": "/run/t", "XDG_STATE_HOME": "/home/x/st"}):
            for name, text in {"home": HT.unit_text(), "watch": W.unit_text(self.root)}.items():
                env = _keys(text)["Environment"]
                self.assertIn('"TMUX_TMPDIR=/run/t"', env, name)
                self.assertIn('"XDG_STATE_HOME=/home/x/st"', env, name)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TMUX_TMPDIR", None)
            os.environ.pop("XDG_STATE_HOME", None)
            env = _keys(HT.unit_text())["Environment"]
            self.assertFalse(any("TMUX_TMPDIR" in e or "XDG_STATE_HOME" in e for e in env))

    def test_a_percent_sign_in_the_path_is_escaped(self):
        with mock.patch.dict(os.environ, {"PATH": "/opt/100%/bin"}):
            self.assertIn('"PATH=/opt/100%%/bin"', _keys(HT.unit_text())["Environment"])

    def test_stopping_the_service_leaves_the_chats_alone(self):
        for name, text in self.texts.items():
            self.assertEqual(_keys(text).get("KillMode"), ["process"], name)

    def test_chats_do_not_inherit_a_low_priority(self):
        for name, text in self.texts.items():
            self.assertNotIn("Nice", _keys(text), name)

    def test_it_restarts_after_a_crash(self):
        for name, text in self.texts.items():
            self.assertEqual(_keys(text).get("Restart"), ["on-failure"], name)

    @unittest.skipUnless(shutil.which("systemd-analyze"), "systemd-analyze not installed")
    def test_systemd_accepts_the_units(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d) / "acme-app"
            root.mkdir()
            for f in (HT.write_unit(Path(d) / "u"), W.write_unit(root, Path(d) / "u")):
                r = subprocess.run(["systemd-analyze", "verify", "--user", str(f)], capture_output=True, text=True)
                bad = [x for x in (r.stdout + r.stderr).splitlines() if f.name in x]
                self.assertEqual(bad, [], f.name)


if __name__ == "__main__":
    unittest.main()
