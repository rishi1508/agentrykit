"""An open pane starts itself again on new code, only when nobody uses it. In a real terminal (a pty)."""
import os
import pty
import select
import subprocess
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PROG = """
import os, sys, time
sys.path.insert(0, os.environ["KIT"])
from agentrykit import boardpane as B, watcher as W
B.RENEW_EVERY, B.RENEW_IDLE = 0.1, 0.6
W.kit_head = lambda: "old"
again = os.environ.get("AGAIN")
W.restart_due = lambda started, cfg, said: started == "old" and not again and os.path.exists(os.environ["NEWER"])
print("AGAIN" if again else "FIRST", *sys.argv[1:], flush=True)
os.environ["AGAIN"] = "1"
if again: sys.exit()
with B._Keys(sys.stdout, renew=lambda: not os.path.exists(os.environ["BUSY"])) as keys:
    end = time.monotonic() + 20
    while time.monotonic() < end:
        k = keys.read(0.05)
        if k: print("key", k, flush=True)
"""


class RenewTest(unittest.TestCase):
    def setUp(self):
        import tempfile
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.newer, self.busy, f = Path(t.name, "newer"), Path(t.name, "busy"), Path(t.name, "p.py")
        f.write_text(PROG)
        self.fd, slave = pty.openpty()
        env = {**{k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE", "AGAIN")},
               "KIT": str(ROOT), "NEWER": str(self.newer), "BUSY": str(self.busy)}
        self.p = subprocess.Popen([sys.executable, str(f), "--watch", "5"], stdin=slave, stdout=slave, stderr=slave, env=env, close_fds=True)
        os.close(slave)
        self.addCleanup(os.close, self.fd)
        self.addCleanup(self.p.wait)
        self.addCleanup(self.p.kill)
        self.text = ""
        self.assertTrue(self.see("FIRST --watch 5", 20), self.text)

    def see(self, what, seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end and what not in self.text:
            if select.select([self.fd], [], [], 0.05)[0]:
                try:
                    self.text += os.read(self.fd, 4096).decode(errors="replace")
                except OSError:
                    break
        return what in self.text

    def test_it_starts_again_with_its_own_arguments(self):
        self.assertFalse(self.see("AGAIN", 1.5), "no new code: it stays")
        self.newer.touch()
        self.assertTrue(self.see("AGAIN --watch 5", 15), self.text)

    def test_not_while_somebody_types_or_reads(self):
        self.busy.touch()
        self.newer.touch()
        self.assertFalse(self.see("AGAIN", 1.5), "something is open or scrolled")
        os.write(self.fd, b"x")
        self.assertTrue(self.see("key x", 5))
        self.busy.unlink()
        end = time.monotonic() + 1.5
        while time.monotonic() < end:
            os.write(self.fd, b"x")
            self.assertFalse(self.see("AGAIN", 0.1), "somebody types")
        self.assertTrue(self.see("AGAIN", 15))

    def test_the_terminals_own_answers_are_no_hand(self):
        self.newer.touch()
        end = time.monotonic() + 10
        while time.monotonic() < end and "AGAIN" not in self.text:
            try:
                os.write(self.fd, b"\x1b]11;rgb:0000/0000/0000\x1b\\")
            except OSError:
                break
            self.see("AGAIN", 0.2)
        self.assertIn("AGAIN", self.text)


class ScrolledTest(unittest.TestCase):
    def test_tmux_copy_mode_holds_it(self):
        from unittest import mock
        from agentrykit import boardpane as B
        for said, held in (("1\n", True), ("0\n", False), ("", True)):
            with mock.patch.dict(os.environ, {"TMUX_PANE": "%1"}), mock.patch("subprocess.run", return_value=mock.Mock(stdout=said)):
                self.assertEqual(B._scrolled_up(), held)


if __name__ == "__main__":
    unittest.main()
