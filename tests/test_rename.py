"""Rename everywhere: config, registry, tmux session/windows, live chats, open
tickets, notes, the "formerly" header, main's outbox; a re-run is a no-op."""
import datetime as dt
import json
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_registry import Base  # noqa: E402

from agentrykit import board as B  # noqa: E402
from agentrykit import cockpit as CK  # noqa: E402
from agentrykit import cockpitbar as CB  # noqa: E402
from agentrykit import launch as L  # noqa: E402
from agentrykit import projects as PJ  # noqa: E402
from agentrykit import registry as R  # noqa: E402
from agentrykit import rename as RN  # noqa: E402
from agentrykit import settings as S  # noqa: E402
from agentrykit import util  # noqa: E402
from agentrykit import watcher as W  # noqa: E402

CONFIG = '[project]\nname = "acme-app"\n\n[roles.assistant]\n\n[roles.developer]\n'


class FakeTmux:
    """Just enough tmux: sessions -> windows -> panes, with pane options."""

    def __init__(self):
        self.sessions: dict[str, list[dict]] = {}
        self.calls: list[tuple] = []
        self.opts: dict[str, dict[str, str]] = {}           # session options

    def add(self, sess, window, pane, **opts):
        self.sessions.setdefault(sess, []).append({"window": window, "wid": "@" + window, "pane": pane, **opts})

    def _sess(self, t):
        return t.lstrip("=").split(":")[0]

    def __call__(self, *args, check=True):
        self.calls.append(args)
        cmd, a = args[0], list(args[1:])
        if cmd == "list-sessions":
            return "\n".join(self.sessions) + "\n"
        if cmd == "rename-session":
            self.sessions[a[-1]] = self.sessions.pop(self._sess(a[1]))
            return ""
        if cmd == "list-windows":
            seen = {}
            for p in self.sessions.get(self._sess(a[1]), []):
                seen.setdefault(p["wid"], p["window"])
            return "".join(f"{w}{L.SEP}{n}\n" for w, n in seen.items())
        if cmd == "rename-window":
            for ps in self.sessions.values():
                for p in ps:
                    if p["wid"] == a[1]:
                        p["window"] = a[2]
            return ""
        if cmd == "list-panes":
            return "".join(L.SEP.join([p["pane"], "1", p["window"], p.get("ticket", ""), p.get("role", ""), "",
                                       p.get("name", "")]) + "\n" for p in self.sessions.get(self._sess(a[2]), []))
        if cmd == "display-message":                      # tmux 3.4: a target that does not resolve (a window
            return "%0\n"                                  # gone, `.0` with pane-base-index 1) answers the CURRENT pane
        if cmd == "show-options" and "-t" in a:
            return self.opts.get(self._sess(a[a.index("-t") + 1]), {}).get(a[-1], "") + "\n"
        if cmd == "set-option" and a[0] == "-t":
            self.opts.setdefault(self._sess(a[1]), {})[a[2]] = a[3]
            return ""
        if cmd == "set-option":
            for ps in self.sessions.values():
                for p in ps:
                    if p["pane"] == a[2] and a[3] == L.OPT_NAME:
                        p["name"] = a[4]
            return ""
        return ""


class RenameBase(Base):
    def setUp(self):
        super().setUp()
        self.root = self.repo("acme-app")
        (self.root / ".agentrykit").mkdir()
        (self.root / ".agentrykit" / "config.toml").write_text(CONFIG)
        R.ensure(self.root)
        self.board = B.Board(B.kit_state_dir(self.root))
        self.tmux = FakeTmux()
        self.sent: list[tuple] = []
        patches = [mock.patch.object(L, "tmux", self.tmux),
                   mock.patch.object(W, "lead_pane", lambda cfg: "%1"),     # the exact top-chat lookup
                   mock.patch.object(RN.shutil, "which", lambda _: "/usr/bin/tmux"),
                   mock.patch.object(RN, "rename_live", lambda pane, name, line: self.sent.append((pane, name, line))
                                     or True)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def cockpit(self, proj="acme-app"):
        s = self.sess = L.session_name(B.kit_config(self.root))            # keyed by folder: a rename keeps it
        self.tmux.add(s, "board", "%0")                                     # ensure_session's board window
        self.tmux.add(s, "assistant", "%1")                                 # the top chat (no options)
        self.tmux.add(s, "assistant", "%2")                                 # the board split beside it
        self.tmux.add(s, "developer-T-1", "%3", ticket="T-1", role="developer", name=f"{proj} Developer · T-1")
        self.tmux.add(s, f"{proj}-scratch", "%4")                           # a window named after the project


class RenameTest(RenameBase):
    def test_every_name_site_and_a_rerun_is_a_noop(self):
        self.cockpit()
        t1 = self.board.add("developer", "Fix login")
        self.board.claim(t1["id"], "acme-app Developer · T-1", pane="%3")
        t2 = self.board.add("developer", "Old work")
        self.board.update(t2["id"], status="done", owner="acme-app Developer · T-2")
        t3 = self.board.add("assistant", "Ask the owner", status="blocked")

        did = RN.apply(self.root, "Zeta")
        self.assertTrue(did)
        # 1 config, 2 registry
        self.assertEqual(B.kit_config(self.root)["project"]["name"], "Zeta")
        self.assertEqual(R.resolve(util.project_id(self.root)).name, "Zeta")
        self.assertEqual(R.resolve("zeta").root, self.root.resolve())
        # 3 session, 4 windows
        self.assertEqual(list(self.tmux.sessions), [self.sess])
        self.assertEqual(L.session_name(B.kit_config(self.root)), self.sess)
        self.assertIn("Zeta-scratch", {p["window"] for p in self.tmux.sessions[self.sess]})
        # the header, the terminal tab title and the menu title carry the new name
        o = self.tmux.opts[self.sess]
        self.assertEqual(o["@ak_label"], "Zeta")
        self.assertEqual(o["set-titles-string"], "Zeta · #W")
        self.assertEqual(o["status-left"], CB.left("Zeta"))
        self.assertNotIn("ACME-APP", o["status-left"])
        self.assertIn("header and tab title -> Zeta", did)
        # 5 + 9: each live chat once, with the new name and the one line; not the board panes
        self.assertEqual(sorted(self.sent), [("%1", "Zeta's Assistant", "The project is now called Zeta."),
                                             ("%3", "Zeta Developer · T-1", "The project is now called Zeta.")])
        # 7 owners of open tickets; done tickets are history
        t = self.board.get(t1["id"])
        self.assertEqual((t["owner"], t["claim"]["owner"]), ("Zeta Developer · T-1", "Zeta Developer · T-1"))
        self.assertEqual(self.board.get(t2["id"])["owner"], "acme-app Developer · T-2")
        # 11 notes kept, one rename note per open ticket
        for tid, n in ((t1["id"], 1), (t2["id"], 0), (t3["id"], 1)):
            texts = [x["text"] for x in self.board.get(tid)["notes"]]
            self.assertEqual(texts.count("renamed acme-app → Zeta"), n, tid)
        self.assertIn("claimed by acme-app Developer · T-1", [x["text"] for x in self.board.get(t1["id"])["notes"]])
        # 13 main hears it
        box = PJ.home_dir() / "outbox" / "_main" / "main"
        self.assertIn("now called Zeta", box.read_text())
        # grep: config, registry, board JSON minus notes (and minus done history) hold no old name
        self.assertNotIn("acme-app", util.config_path(self.root).read_text())
        reg = R.path().read_text().replace(str(self.root.resolve()), "<root>").replace(util.project_id(self.root), "<key>")
        self.assertNotIn("acme-app", reg)
        for t in self.board.all():
            if t["status"] != "done":
                self.assertNotIn("acme-app", json.dumps({k: v for k, v in t.items() if k != "notes"}))

        sent, calls = list(self.sent), len(box.read_text().splitlines())
        self.assertEqual(RN.apply(self.root, "Zeta"), [])                  # re-run: nothing to do
        self.assertEqual(self.sent, sent)
        self.assertEqual(len(box.read_text().splitlines()), calls)
        self.assertEqual([x["text"] for x in self.board.get(t3["id"])["notes"]].count("renamed acme-app → Zeta"), 1)

    def test_a_half_done_rename_finishes_on_rerun(self):
        self.cockpit()
        t1 = self.board.add("developer", "Fix login")
        self.board.claim(t1["id"], "acme-app Developer · T-1")
        with mock.patch.object(RN, "_tmux_steps", side_effect=OSError("killed")):
            with self.assertRaises(OSError):
                RN.apply(self.root, "Zeta")
        self.assertEqual(B.kit_config(self.root)["project"]["name"], "Zeta")     # config went first
        RN.apply(self.root, "Zeta")
        self.assertEqual(list(self.tmux.sessions), [self.sess])
        self.assertEqual(self.board.get(t1["id"])["owner"], "Zeta Developer · T-1")
        self.assertEqual(len(self.sent), 2)

    def test_board_and_state_stay_put(self):
        t = self.board.add("developer", "x")
        before = B.kit_state_dir(self.root)
        RN.apply(self.root, "Zeta")
        self.assertEqual(B.kit_state_dir(self.root), before)
        self.assertEqual(B.Board(B.kit_state_dir(self.root)).get(t["id"])["title"], "x")

    def test_a_prefix_name_is_not_rewritten_twice(self):
        t = self.board.add("developer", "x")
        self.board.claim(t["id"], "acme-app Developer · T-1")
        RN.apply(self.root, "acme")
        self.assertEqual(self.board.get(t["id"])["owner"], "acme Developer · T-1")
        RN.apply(self.root, "acme-app")
        self.assertEqual(self.board.get(t["id"])["owner"], "acme-app Developer · T-1")

    def test_a_top_chat_that_is_not_alive_is_not_renamed(self):
        self.cockpit()
        with mock.patch.object(W, "lead_pane", lambda cfg: None):     # no top chat started by `agentrykit launch`
            RN.apply(self.root, "Zeta")
        self.assertEqual([x[0] for x in self.sent], ["%3"])           # the board split / a stray pane is never typed into

    def test_refusals(self):
        other = self.repo("other")
        (other / ".agentrykit").mkdir()
        (other / ".agentrykit" / "config.toml").write_text(CONFIG.replace("acme-app", "beta"))
        R.ensure(other)
        with self.assertRaises(RN.RenameError):
            RN.apply(self.root, "BETA")
        with self.assertRaises(RN.RenameError):
            RN.apply(self.root, "  ")
        self.tmux.add("agentrykit-gamma", "x", "%9")      # someone's session of that name is no obstacle now:
        RN.apply(self.root, "gamma")                      # the cockpit is keyed by folder, not by name
        RN.apply(self.root, "acme-app")
        self.assertEqual(B.kit_config(self.root)["project"]["name"], "acme-app")

    def test_legacy_state_keyed_by_name_moves(self):
        legacy = util.state_dir(self.root, "acme-app")
        folder = util.state_dir(self.root)
        if legacy == folder:                                     # folder and name agree here: make them differ
            (self.root / ".agentrykit" / "config.toml").write_text(CONFIG.replace("acme-app", "legacy-name"))
            legacy = util.state_dir(self.root, "legacy-name")
        old = B.Board(legacy)
        t = old.add("developer", "kept")
        self.assertEqual(B.kit_state_dir(self.root), legacy)     # still found before the move
        RN.apply(self.root, "Zeta")
        self.assertEqual(B.kit_state_dir(self.root), folder)
        self.assertEqual(B.Board(folder).get(t["id"])["title"], "kept")
        self.assertFalse(legacy.exists())


class SurfacesTest(RenameBase):
    def test_cli_and_settings_route_here(self):
        self.cockpit()
        rc, out, err = self.ak("projects", "rename", "acme-app", "Zeta")
        self.assertEqual(rc, 0, err)
        self.assertIn("project.name = Zeta", out)
        self.assertIn("header and tab title -> Zeta", out)
        rc, _, err = self.ak("projects", "rename", "Zeta", "")
        self.assertEqual(rc, 2)
        self.assertIn("empty", err)
        m = S.Settings(self.root)
        self.assertIn("renamed to Omega", m.set_value("project.name", "Omega"))
        self.assertEqual(R.resolve(util.project_id(self.root)).name, "Omega")
        self.assertEqual(self.tmux.opts[self.sess]["set-titles-string"], "Omega · #W")    # the settings path too
        m.reset("project.name")
        self.assertEqual(R.resolve(util.project_id(self.root)).name, "acme-app")

    def test_formerly_header_for_seven_days(self):
        RN.apply(self.root, "Zeta")
        cfg = B.kit_config(self.root)
        with mock.patch.object(L, "running_workers", return_value=[]), \
                mock.patch.object(L, "has_session", return_value=False):
            self.assertIn("# Zeta (formerly acme-app):", CK.status(self.root, cfg))
        at = dt.datetime.fromisoformat(RN.record(self.root)["at"])
        self.assertEqual(RN.formerly(self.root, "Zeta", at + dt.timedelta(days=6)), "acme-app")
        self.assertEqual(RN.formerly(self.root, "Zeta", at + dt.timedelta(days=8)), "")
        self.assertEqual(RN.formerly(self.root, "Other"), "")
