"""Home: one tab per registered project in the Home session, and Home's main chat.

Isolation: a tmp registry and profile, tmp project folders, a private tmux server (TMUX_TMPDIR in the tmp dir,
TMUX/TMUX_PANE unset), a fake claude on PATH; never a real project's .agentrykit config or Claude config dir.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import apex as A
from agentrykit import cockpitbar as CB
from agentrykit import home as H
from agentrykit import launch as L
from agentrykit import registry as R

HAVE_TMUX = bool(shutil.which("tmux"))


class Isolated(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = self.t = Path(self.tmp.name).resolve()
        (t / "bin").mkdir()
        (t / "tmux").mkdir(mode=0o700)
        claude = t / "bin" / "claude"
        claude.write_text("#!/bin/sh\nexit 0\n")
        claude.chmod(0o755)
        self.env = mock.patch.dict(os.environ, {
            "PATH": f"{t / 'bin'}{os.pathsep}{os.environ['PATH']}", "TMUX_TMPDIR": str(t / "tmux"),
            "XDG_STATE_HOME": str(t / "state"), "XDG_CONFIG_HOME": str(t / "config"),
            "AGENTRYKIT_REGISTRY": str(t / "projects.toml"), "AGENTRYKIT_PROFILE": str(t / "profile.toml"),
            "HOME": str(t / "home"), "CLAUDE_CONFIG_DIR": str(t / "acc1")})
        self.env.start()
        for k in ("TMUX", "TMUX_PANE", "AGENTRYKIT_ROOT", "AGENTRYKIT_HOME", "AGENTRYKIT_ROLE", "AGENTRYKIT_STATE_DIR"):
            os.environ.pop(k, None)
        (t / "home").mkdir()

    def tearDown(self):
        if HAVE_TMUX:
            L.kill_private_server()
        self.env.stop()
        self.tmp.cleanup()

    def project(self, name: str) -> R.Project:
        root = self.t / name
        (root / ".agentrykit").mkdir(parents=True)
        (root / ".agentrykit" / "config.toml").write_text(f'[project]\nname = "{name}"\n')
        return R.ensure(root)[0]


def tm(*a: str) -> str:
    return subprocess.run(["tmux", "-u", *a], capture_output=True, text=True).stdout


@unittest.skipUnless(HAVE_TMUX, "needs tmux")
class Tabs(Isolated):
    def setUp(self):
        super().setUp()
        self.zeta = self.project("zeta")          # running (sorts after alpha by name, before it as running)
        self.alpha = self.project("alpha")        # not running
        self.sess = A.project_session(self.zeta)
        tm("new-session", "-d", "-s", self.sess, "-n", "board", "sleep", "300")
        self.home_wid = tm("new-window", "-d", "-t", f"={self.sess}:", "-n", "home", "-P", "-F", "#{window_id}",
                           "sleep", "300").strip()
        self.chat = tm("list-panes", "-t", self.home_wid, "-F", "#{pane_id}").strip()
        tm("set-option", "-p", "-t", self.chat, L.OPT_ROLE, "assistant")
        self.board = tm("split-window", "-d", "-t", self.home_wid, "-P", "-F", "#{pane_id}", "sleep", "300").strip()
        tm("new-window", "-d", "-t", f"={self.sess}:", "-n", "status", "sleep", "300")
        tm("new-session", "-d", "-s", A.SESSION, "-n", "main", "sleep", "300")
        tm("new-window", "-d", "-t", f"={A.SESSION}:", "-n", "status", "sleep", "300")
        self.working = set()

    def capture(self, pane):
        return "✻ Thinking… (esc to interrupt)" if pane in self.working else "> "

    def tabs(self, sess=A.SESSION):
        rows = tm("list-windows", "-t", f"={sess}", "-F",
                  "#{window_id}|#{window_name}|#{@apex_name}|#{@apex_live}|#{@apex_linked}").splitlines()
        return [dict(zip(("id", "name", "apex", "live", "linked"), r.split("|"))) for r in rows]

    def look(self, sess, wid):
        """The tab exactly as tmux draws it in `sess` (format expanded there; styles stripped)."""
        import re
        out = tm("display-message", "-p", "-t", f"={sess}:{wid}", "#{E:window-status-format}")
        return re.sub(r"#\[[^\]]*\]", "", out).strip()

    def test_tabs_colours_and_order(self):
        self.working.add(self.chat)
        A.tick(self.capture)
        tabs = self.tabs()
        self.assertEqual([t["name"] for t in tabs[:2]], ["main", "status"])
        self.assertEqual([t["apex"] for t in tabs[2:]], ["zeta", "alpha"])        # running, then not running
        z, a = tabs[2], tabs[3]
        self.assertEqual(z["id"], self.home_wid)                                   # the project's OWN window
        self.assertEqual((z["linked"], z["live"]), ("1", "2"))
        self.assertEqual((a["linked"], a["live"]), ("0", "0"))
        apex_panes = tm("list-panes", "-t", f"={A.SESSION}:{z['id']}", "-F", "#{pane_id}").split()
        self.assertEqual(sorted(apex_panes), sorted([self.chat, self.board]))     # same panes, not copies
        self.assertEqual(self.look(A.SESSION, z["id"]), "zeta ●")
        self.assertEqual(self.look(A.SESSION, a["id"]), "alpha")
        self.assertEqual(self.look(self.sess, self.home_wid), "home")             # the project's own look
        self.working.clear()
        A.tick(self.capture)
        self.assertEqual(self.look(A.SESSION, self.home_wid), "zeta ○")
        import time
        for _ in range(50):                                                        # the grey tab's pane says so
            if "alpha is not running" in tm("capture-pane", "-p", "-t", f"={A.SESSION}:{a['id']}"):
                break
            time.sleep(0.1)
        self.assertIn("alpha is not running", tm("capture-pane", "-p", "-t", f"={A.SESSION}:{a['id']}"))

    def test_placeholder_becomes_the_real_tab_and_down_closes_it(self):
        A.tick(self.capture)
        grey = self.tabs()[3]["id"]
        sess2 = A.project_session(self.alpha)                                      # alpha's cockpit starts
        tm("new-session", "-d", "-s", sess2, "-n", "home", "sleep", "300")
        a_home = tm("list-windows", "-t", f"={sess2}", "-F", "#{window_id}").strip()
        A.tick(self.capture)
        ids = [t["id"] for t in self.tabs()]
        self.assertNotIn(grey, ids)
        self.assertEqual(ids[2:], [a_home, self.home_wid])                         # both running: by name
        L.kill_session(sess2)                                                      # `ak down` in alpha
        self.assertNotIn(a_home, [t["id"] for t in self.tabs()])
        A.tick(self.capture)
        self.assertEqual([t["apex"] for t in self.tabs()[2:]], ["zeta", "alpha"])
        self.assertEqual(self.tabs()[3]["linked"], "0")

    def test_orphan_left_by_a_plain_kill_session_is_closed(self):
        A.tick(self.capture)
        tm("kill-session", "-t", f"={self.sess}")                                   # tmux keeps it in Home
        self.assertIn(self.home_wid, [t["id"] for t in self.tabs()])
        A.tick(self.capture)
        self.assertNotIn(self.home_wid, [t["id"] for t in self.tabs()])

    def test_removed_project_is_unlinked_never_killed(self):
        A.tick(self.capture)
        R.remove(self.zeta.key)
        A.tick(self.capture)
        self.assertNotIn(self.home_wid, [t["id"] for t in self.tabs()])
        self.assertIn(self.home_wid, [t["id"] for t in self.tabs(self.sess)])     # still the project's
        self.assertTrue(tm("list-panes", "-t", self.chat, "-F", "#{pane_id}").strip())

    def test_project_tick_never_moves_apex_tabs(self):
        A.tick(self.capture)
        before = [t["id"] for t in self.tabs()]
        tm("set-option", "-t", f"={self.sess}:", CB.OPT_ROLES, "developer")
        tm("set-option", "-t", f"={self.sess}:", CB.OPT_ROOT, str(self.zeta.root))
        with mock.patch.object(CB, "open_role_tab"), mock.patch.object(CB, "keys_ok", return_value=True):
            CB.tick(self.sess, capture=self.capture)
        self.assertEqual([t["id"] for t in self.tabs()], before)

    def test_cockpit_tick_routes_the_apex_session(self):
        with mock.patch.object(A, "tick") as t, mock.patch.object(CB, "keys_ok", return_value=True):
            CB.tick(A.SESSION)
        t.assert_called_once()


class Menu(Isolated):
    def test_apex_menu_offers_project_actions(self):
        items = A.menu_items("c1", "%1")
        for label in ("  Start a project's cockpit…", "  Add a project…", "  Rename a project…",
                      "  Pause or resume a project…", "  Remove a project…"):
            self.assertIn(label, items)

    def test_remove_asks_then_forgets_by_key(self):
        p = self.project("zeta")
        title, items = A.submenu("c1", "%1", "apex-remove")
        self.assertEqual(items[0], "zeta")
        self.assertIn(f"apex-remove:{p.key}", items[2])
        title, items = A.submenu("c1", "%1", f"apex-remove:{p.key}")
        self.assertEqual(title, "Remove zeta?")
        self.assertIn(f"projects remove {p.key}", items[2])
        self.assertEqual(items[-3], "Cancel")

    def test_rename_popup_runs_projects_rename(self):
        p = self.project("zeta")
        runs = []
        run = lambda argv, **k: runs.append(argv) or subprocess.CompletedProcess(argv, 0, "renamed", "")
        with mock.patch("time.sleep"):
            A.prompt("rename", p.key, inp=lambda _: "Zed", out=open(os.devnull, "w"), run=run)
        self.assertEqual(runs[0][-4:], ["projects", "rename", p.key, "Zed"])

    def test_placeholder_starts_the_cockpit_in_the_project_folder(self):
        p = self.project("zeta")
        seen = []
        answers = iter(["", ""])

        def inp(_):
            try:
                return next(answers)
            except StopIteration:
                raise EOFError
        run = lambda argv, **k: seen.append((argv, k)) or subprocess.CompletedProcess(argv, 0, "", "")
        with mock.patch.dict(os.environ, {"AGENTRYKIT_HOME": "/x", "AGENTRYKIT_ROLE": "main"}):
            A.placeholder(p.key, inp=inp, out=open(os.devnull, "w"), run=run)
        argv, k = seen[0]
        self.assertEqual(argv[-2:], ["up", "--no-attach"])
        self.assertEqual(k["cwd"], str(p.root))
        self.assertNotIn("AGENTRYKIT_HOME", k["env"])
        self.assertNotIn("AGENTRYKIT_ROLE", k["env"])


class MainChat(Isolated):
    """Home's main chat: a stable id in _home/chats/main, resumed by it."""

    def setUp(self):
        super().setUp()
        self.acct = self.t / "acc1"
        self.acct.mkdir()
        (self.t / "profile.toml").write_text(f'[claude]\nconfig_dir = "{self.acct}"\n')
        self.home = self.t / "_home"

    def build(self):
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.acct)}):
            return L.build_home_command(self.home, "Home", "agent", chat=True)

    def test_resumed_after_a_restart(self):
        argv, env = self.build()
        sid = argv[argv.index("--session-id") + 1]
        from agentrykit import share
        first = share.transcript(self.acct, self.home, sid)
        first.parent.mkdir(parents=True)
        first.write_text('{"type":"user"}\n')                                      # claude wrote the chat
        argv2, _ = self.build()
        self.assertEqual(argv2[argv2.index("--resume") + 1], sid)

    def test_launch_main_uses_session_args(self):
        with mock.patch.object(H, "home_dir", return_value=self.home), \
                mock.patch.object(H, "assistant_name", return_value="Home"), \
                mock.patch("os.execvpe", side_effect=lambda f, argv, env: (_ for _ in ()).throw(SystemExit(argv))), \
                mock.patch.object(L, "pretrust"), mock.patch("os.chdir"):
            with self.assertRaises(SystemExit) as e:
                H.launch_main()
        argv = e.exception.code
        sid = (self.home / "chats" / "main").read_text().strip()
        self.assertEqual(argv[argv.index("--session-id") + 1], sid)
        self.assertTrue(argv[-1].startswith("You are Home"))                      # the message stays last

    def test_home_starts_with_an_autocompact_limit(self):
        """Without one the main chat grew to the model's whole 1M window."""
        from agentrykit import registry as G
        limit = lambda argv: argv[argv.index("--autocompact") + 1]        # noqa: E731
        self.assertEqual(limit(self.build()[0]), "400k")
        G.set_home("autocompact_k", "250")
        self.assertEqual(limit(self.build()[0]), "250k")
        with self.assertRaises(G.RegistryError):
            G.set_home("autocompact_k", "900")

    def test_without_chat_flag_no_session_args(self):
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.acct)}):
            argv, _ = L.build_home_command(self.home, "Home", "agent")
        self.assertNotIn("--session-id", argv)
        self.assertNotIn("--resume", argv)


if __name__ == "__main__":
    unittest.main()
