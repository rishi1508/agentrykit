"""A tmux kill that names no socket of its own hits the server the chat runs in. Once a chat's
`TMUX_TMPDIR=… tmux kill-server` ran inside a cockpit pane, $TMUX beat TMUX_TMPDIR, and every cockpit on the
person's default server died. The guard refuses it, the kit's own tests and tools stop only private servers by
socket, `ak doctor` lists such lines in a repo, and this repo carries none."""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import doctor as D
from agentrykit import launch as L
from c_helpers import sh
from test_guard_bypass import Base

KIT = Path(__file__).resolve().parent.parent
UID = os.getuid()


class GuardTest(Base):
    def test_kill_without_its_own_socket_is_refused(self):
        self.blocked("tmux kill-server", "TMUX_TMPDIR=/tmp/x tmux kill-server", "env TMUX_TMPDIR=/tmp/x tmux kill-server",
                     "tmux kill-session", "tmux kill-session -t =agentrykit-acme", "tmux kill-window -t x",
                     "tmux -u kill-server", "echo hi; tmux kill-server", "tmux -L akt ls; tmux kill-server",
                     "bash -c 'tmux kill-server'", "tmux -L default kill-server", "tmux -Ldefault kill-server",
                     f"tmux -S /tmp/tmux-{UID}/default kill-server",
                     """python3 -c 'import subprocess; subprocess.run(["tmux", "kill-server"])'""")

    def test_the_server_this_chat_runs_in_is_refused_by_socket_too(self):
        with mock.patch.dict(os.environ, {"TMUX": "/run/x/cockpit-sock,123,0"}):
            self.blocked("tmux -S /run/x/cockpit-sock kill-server", "tmux -S /run/x/cockpit-sock kill-session -t a")

    def test_a_private_server_may_be_stopped(self):
        self.allowed("env -u TMUX tmux -L akt-1 kill-server", "tmux -uL akt kill-session -t =x",
                     "tmux -L akt kill-window -t a:1", "tmux -S /tmp/akt-q/tmux-1/default kill-server",
                     """python3 -c 'import subprocess; subprocess.run(["tmux", "-L", "x", "kill-server"])'""",
                     "tmux ls", "tmux list-sessions")

    def test_other_write_verbs_stay_launchers(self):
        self.blocked("tmux -L akt new-session -d", "tmux -L akt kill-server \\; new-session -d")


class KillPrivateServerTest(unittest.TestCase):
    def test_refuses_the_default_and_the_panes_server(self):
        self.assertFalse(L.kill_private_server({"PATH": os.environ["PATH"]}))
        self.assertFalse(L.kill_private_server({"PATH": os.environ["PATH"], "TMUX_TMPDIR": "/tmp"}))
        d = tempfile.mkdtemp(prefix="akk-", dir="/tmp")
        self.addCleanup(shutil.rmtree, d, True)
        own = f"{d}/tmux-{UID}/default"
        self.assertFalse(L.kill_private_server({"PATH": os.environ["PATH"], "TMUX_TMPDIR": d, "TMUX": f"{own},1,0"}))

    @unittest.skipUnless(shutil.which("tmux"), "needs tmux")
    def test_stops_only_its_own_server_even_with_tmux_set(self):
        d = tempfile.mkdtemp(prefix="akk-", dir="/tmp")
        self.addCleanup(shutil.rmtree, d, True)
        env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
        mine, other = ["tmux", "-u", "-S", f"{d}/a"], ["tmux", "-u", "-S", f"{d}/b"]
        for t in (mine, other):
            subprocess.run([*t, "new-session", "-d", "-s", "x", "sleep 60"], env=env, check=True)
        self.addCleanup(subprocess.run, [*other, "kill-server"], env=env, capture_output=True)
        os.makedirs(f"{d}/tmux-{UID}", exist_ok=True)
        os.symlink(f"{d}/a", f"{d}/tmux-{UID}/default")
        # $TMUX names the other server, as it would in a pane: the kill still goes to TMUX_TMPDIR's own socket
        self.assertTrue(L.kill_private_server({**env, "TMUX_TMPDIR": d, "TMUX": f"{d}/b,1,0"}))
        alive = lambda t: subprocess.run([*t, "has-session", "-t", "x"], env=env, capture_output=True).returncode == 0  # noqa: E731
        self.assertFalse(alive(mine))
        self.assertTrue(alive(other))


class RepoLintTest(unittest.TestCase):
    def test_lines_flagged(self):
        text = "\n".join([
            "tmux kill-server",                                         # 1 flagged
            "env -u TMUX tmux -L t kill-server",                        # 2
            'subprocess.run(["tmux", "kill-server"])',                  # 3 flagged
            'L.tmux("kill-server", check=False)',                       # 4 flagged
            'tmux("kill-session", "-t", f"={s}")',                      # 5 a named target
            "tmux kill-window",                                         # 6 flagged: the pane's own window
            "tmux kill-server  # ak: tmux-kill-ok",                     # 7 opted out
            "tmux -S \"$D/sock\" kill-server",                          # 8
            "echo tmux-1000/default kill-server-ish",                   # 9 not a tmux call
        ])
        self.assertEqual(D.tmux_kill_lines(text), [1, 3, 4, 6])

    def test_this_repo_has_none(self):
        """The kit's own tests, tools and bench stop only private servers, by socket."""
        self.assertEqual([x for x in D.scan_tmux_kills(KIT) if not x.startswith("tests/test_tmux_kill.py:")], [])

    def test_scan_reads_tracked_code_not_docs(self):
        d = Path(tempfile.mkdtemp(prefix="akk-"))
        self.addCleanup(shutil.rmtree, d, True)
        sh("git init -q -b main", d)
        (d / "clean.sh").write_text("tmux kill-server\n")
        (d / "notes.md").write_text("never run tmux kill-server\n")
        sh("git add -A", d)
        self.assertEqual(D.scan_tmux_kills(d), ["clean.sh:1"])


if __name__ == "__main__":
    unittest.main()
