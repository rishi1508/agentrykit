"""The watcher outlives a broken config and a crashing duty: it says so once and carries on."""
from __future__ import annotations

import contextlib
import io
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from c_helpers import TempRepo  # noqa: E402

from agentrykit import watcher as W  # noqa: E402

GOOD = '[schedule]\nquiet_hours = ""\n[watch]\ndispatch = false\n[lead]\nmode = "none"\n'


class TestSurvives(unittest.TestCase):
    def setUp(self):
        self.r = TempRepo(GOOD)
        self.root = self.r.root
        self.cfg_file = self.root / ".agentrykit" / "config.toml"

    def tearDown(self):
        self.r.cleanup()

    def _run(self, ticks, **patches):
        err = io.StringIO()
        with contextlib.ExitStack() as st:
            for name, m in patches.items():
                st.enter_context(mock.patch.object(W, name, m))
            st.enter_context(contextlib.redirect_stderr(err))
            code = W.run(self.root, interval=0.01, max_ticks=ticks, dispatch=False)
        return code, err.getvalue()

    def test_a_typo_in_the_config_does_not_kill_the_watcher(self):
        seen = []

        def once(root, cfg, **_kw):
            seen.append(cfg.get("lead", {}).get("mode"))
            self.cfg_file.write_text(GOOD + "[watch\n")      # the typo lands while it runs

        code, err = self._run(3, run_once=once)
        self.assertEqual(code, 0)
        self.assertEqual(seen, ["none"] * 3, "it keeps ticking on the last good config")
        self.assertIn("config.toml line 7", err)
        self.assertEqual(err.count("config.toml line 7"), 1, "the same error is said once, not every tick")
        self.assertIsNone(W.running_pid(self.root))

    def test_a_config_broken_from_the_start_waits_for_the_fix(self):
        self.cfg_file.write_text(GOOD + "[watch\n")
        seen = []

        def once(root, cfg, **_kw):
            seen.append(1)

        code, err = self._run(2, run_once=once)
        self.assertEqual(code, 0)
        self.assertEqual(seen, [], "nothing runs on a config nobody could read")
        self.assertIn("config.toml line 7", err)

    def test_a_crashing_duty_does_not_stop_the_loop(self):
        ticks = []
        code, err = self._run(2, run_once=lambda *a, **k: ticks.append(1),
                              duties_once=mock.Mock(side_effect=RuntimeError("boom")),
                              shared_board_once=mock.Mock(side_effect=OSError("disk")))
        self.assertEqual(code, 0)
        self.assertEqual(len(ticks), 2)
        self.assertIn("boom", err)
        self.assertIn("disk", err)

    def test_a_duty_that_keeps_crashing_is_said_once_and_again_when_it_changes(self):
        duty = mock.Mock(side_effect=[RuntimeError("boom")] * 3 + [RuntimeError("other")])
        code, err = self._run(4, run_once=lambda *a, **k: None, duties_once=duty)
        self.assertEqual(code, 0)
        self.assertEqual(duty.call_count, 4, "it still tries every tick")
        self.assertEqual(err.count("boom"), 1, "the same crash is said once, not every tick")
        self.assertEqual(err.count("other"), 1)


if __name__ == "__main__":
    unittest.main()
