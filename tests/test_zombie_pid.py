"""A zombie pid is not a live gate-queue waiter, and the watcher waits for the merges it respawns."""
import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from agentrykit import merge as M
from agentrykit import slots


def _zombie() -> subprocess.Popen:
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    for _ in range(100):                      # exited, not waited for: state Z
        try:
            if open(f"/proc/{p.pid}/stat").read().rsplit(")", 1)[1].split()[0] == "Z":
                return p
        except OSError:
            break
        time.sleep(0.05)
    raise unittest.SkipTest("no /proc zombie to test with")


class ZombieTest(unittest.TestCase):
    def test_zombie_counts_as_dead_and_leaves_the_queue(self):
        p = _zombie()
        try:
            self.assertFalse(slots._pid_alive(p.pid))
            self.assertTrue(slots._pid_alive(__import__("os").getpid()))
            with tempfile.TemporaryDirectory() as d:
                q = Path(d)
                (q / f"1-{p.pid}.q").write_text(json.dumps({"pid": p.pid, "ts": 1, "label": "merge T-1319"}))
                self.assertEqual(slots._queue_entries(q), [])
                self.assertFalse(list(q.glob("*.q")))
        finally:
            p.wait()

    def test_spawned_merges_are_waited_for(self):
        p = _zombie()
        M._spawned.append(p)
        M._reap_spawned()
        self.assertNotIn(p, M._spawned)
        self.assertFalse(Path(f"/proc/{p.pid}").exists() and
                         open(f"/proc/{p.pid}/stat").read().rsplit(")", 1)[1].split()[0] == "Z")

    def test_a_parked_merge_is_waited_for_too(self):
        """A parked merge ended and stayed a zombie under the watcher for 67 min."""
        from unittest import mock
        import subprocess, sys
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            spawn = lambda cmd, **k: subprocess.Popen([sys.executable, "-c", "pass"])
            with mock.patch.object(M, "state_dir", lambda r: root / "state"), \
                    mock.patch("agentrykit.board.board_for") as bf, mock.patch.object(M, "log_event"):
                bf.return_value.update.return_value = None
                M.park_merge(root, root, "T-9", spawn=spawn)
            p = M._spawned[-1]
            p.wait()
            M._reap_spawned()
            self.assertNotIn(p, M._spawned)


if __name__ == "__main__":
    unittest.main()
