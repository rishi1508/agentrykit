"""The machine registry and `ak projects`."""
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import board as B
from agentrykit import config as C
from agentrykit import doctor as Dr
from agentrykit import init_wizard as W
from agentrykit import projects as PJ
from agentrykit import registry as R
from agentrykit import uninstall as U
from agentrykit import util
from agentrykit.cli import main
from agentrykit.detect import Found

MACHINE = {"system.os": Found("linux", "t"), "system.cores": Found(8, "t"), "system.ram_gb": Found(32.0, "t"),
           "tools.tmux": Found("tmux 3.4", "t"), "tools.claude": Found("1.0", "t"), "tools.git": Found("git", "t")}


REPO = Path(__file__).resolve().parent.parent
CHILD = "import sys; from agentrykit import registry as R; print(R.ensure(sys.argv[1])[1])"


def _ensure_in_child(root) -> subprocess.Popen:
    """A separate process registering `root` (its own fds, so it really contends for the lock)."""
    env = {**os.environ, "PYTHONPATH": str(REPO)}
    return subprocess.Popen([sys.executable, "-c", CHILD, str(root)], env=env, cwd=REPO,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {"AGENTRYKIT_NO_SCOPE": "1",   # no look at the machine's real processes
                                                "AGENTRYKIT_PROFILE": str(self.d / "cfg" / "profile.toml"),
                                                "AGENTRYKIT_ROLES_DIR": str(self.d / "user-roles"),
                                                "CLAUDE_CONFIG_DIR": str(self.d / "claude-home")})
        self.env.start()
        os.environ.pop("AGENTRYKIT_REGISTRY", None)
        os.environ.pop("AGENTRYKIT_STATE_DIR", None)
        os.environ["XDG_STATE_HOME"] = str(self.d / "xdg-state")   # real per-project state dirs

    def tearDown(self):
        self.env.stop()
        os.environ.pop("XDG_STATE_HOME", None)
        self.tmp.cleanup()

    def repo(self, name: str) -> Path:
        root = self.d / name
        util.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
        util.run(["git", "-C", str(root), "-c", "user.email=a@example.invalid", "-c", "user.name=a",
                  "commit", "-q", "--allow-empty", "-m", "x"], check=True)
        return root

    def init(self, root: Path, *sets: str) -> list[str]:
        out: list[str] = []
        rc = W.run_init(root, interactive=False, out=out.append, machine=MACHINE, home=self.d,
                        flags={"set": W.parse_sets(["commands.gate=true", "launch.permission_mode=acceptEdits", *sets]),
                               "no_verify": True, "no_commit": True})
        self.assertEqual(rc, 0, out)
        return out

    def kit_only(self, name: str) -> Path:
        """An initialised-looking project without running init (so nothing registers it)."""
        root = self.repo(name)
        util.atomic_write(util.config_path(root), '[project]\nname = "%s"\n' % root.name)
        return root

    def ak(self, *argv) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = main(list(argv))
        return rc, out.getvalue(), err.getvalue()


class ChatEnvCrossProjectTest(Base):
    """A kit chat's AGENTRYKIT_STATE_DIR holds for its own project only, never for every project."""

    def test_projects_list_from_a_chat_of_a_shows_bs_own_counts(self):
        a, b = self.kit_only("proj-a"), self.kit_only("proj-b")
        R.ensure(a), R.ensure(b)
        ba = B.Board(util.state_dir(a))
        ba.add("developer", "a1")
        bb = B.Board(util.state_dir(b))
        for t in ("b1", "b2"):
            bb.update(bb.add("developer", t)["id"], status="blocked")
        bb.update(bb.add("developer", "b3")["id"], status="review")
        with mock.patch.dict(os.environ, {"AGENTRYKIT_ROOT": str(a), "AGENTRYKIT_STATE_DIR": str(util.state_dir(a))}):
            rc, out, _ = self.ak("projects", "list", "--json")
            self.assertEqual(rc, 0)
            rows = {r["name"]: r for r in json.loads(out)}
            self.assertEqual((rows["proj-a"]["open"], rows["proj-a"]["blocked"]), (1, 0))
            self.assertEqual((rows["proj-b"]["open"], rows["proj-b"]["blocked"], rows["proj-b"]["review"]), (0, 2, 1))

    def test_override_holds_for_the_chats_own_project_and_its_worktrees(self):
        a, b = self.repo("own-a"), self.repo("own-b")
        wt = self.d / "own-a-wt"
        util.run(["git", "-C", str(a), "worktree", "add", "-q", "-b", "x", str(wt)], check=True)
        chat = str(self.d / "chat-state")
        with mock.patch.dict(os.environ, {"AGENTRYKIT_ROOT": str(a), "AGENTRYKIT_STATE_DIR": chat}):
            self.assertEqual(util.state_dir(a, create=False), Path(chat))
            self.assertEqual(util.state_dir(wt, create=False), Path(chat))
            self.assertNotEqual(util.state_dir(b, create=False), Path(chat))
            from agentrykit import _ccommon as K
            self.assertNotEqual(K.state_dir(b), Path(chat))
            self.assertEqual(K.state_dir(a), Path(chat))
            env = util.env_for(b)      # a watcher of B started from A's chat
            self.assertNotIn("AGENTRYKIT_STATE_DIR", env)
            self.assertEqual(env["AGENTRYKIT_ROOT"], str(b))
            self.assertEqual(util.env_for(a)["AGENTRYKIT_STATE_DIR"], chat)
        with mock.patch.dict(os.environ, {"AGENTRYKIT_STATE_DIR": chat}):
            os.environ.pop("AGENTRYKIT_ROOT", None)    # no chat root (tests, unusual setups): holds everywhere
            self.assertEqual(util.state_dir(b, create=False), Path(chat))


class RegistryTest(Base):
    def test_path_sits_next_to_the_profile_and_env_overrides(self):
        self.assertEqual(R.path(), self.d / "cfg" / "projects.toml")
        with mock.patch.dict(os.environ, {"AGENTRYKIT_REGISTRY": str(self.d / "x.toml")}):
            self.assertEqual(R.path(), self.d / "x.toml")

    def test_home_values_default_validate_and_keep_project_rows(self):
        self.assertEqual(R.home_value("max_chats"), 16)    # the default
        self.assertFalse(R.unset_home("max_chats"))
        self.assertFalse(R.path().exists(), "reading or resetting [home] never creates the file")
        R.ensure(self.kit_only("acme-app"), priority="high")
        self.assertEqual(R.set_home("pace_target_pct", "80"), 80)
        with self.assertRaises(R.RegistryError):
            R.set_home("pace_target_pct", "79")
        with self.assertRaises(R.RegistryError):
            R.set_home("assistant_name", "x" * 41)
        self.assertEqual(R.home(), {"pace_target_pct": 80})
        self.assertEqual([p.priority for p in R.load()], ["high"])
        self.assertTrue(R.unset_home("pace_target_pct"))
        self.assertEqual(R.home_value("pace_target_pct"), 85)

    def test_back_compat_no_file_means_no_registry(self):
        root = self.kit_only("acme-app")
        self.assertFalse(R.exists())
        self.assertEqual(R.load(), [])
        self.assertFalse(R.is_registered(root))
        self.assertFalse(R.forget(root))
        self.assertFalse(R.path().exists(), "reads must never create the file")
        rc, out, _ = self.ak("projects", "list")
        self.assertEqual(rc, 0)
        self.assertIn("no projects registered", out)
        self.assertFalse(R.path().exists())

    def test_add_is_idempotent_and_writes_a_private_hand_editable_file(self):
        root = self.kit_only("acme-app")
        p, added = R.ensure(root, "high")
        self.assertTrue(added)
        self.assertEqual((p.name, p.priority, p.paused, p.missing), ("acme-app", "high", False, False))
        self.assertEqual(p.key, util.project_id(root))
        self.assertEqual(p.root, root.resolve())
        _, again = R.ensure(root)
        self.assertFalse(again)
        self.assertEqual(R.path().stat().st_mode & 0o777, 0o600)
        data = tomllib.loads(R.path().read_text())
        self.assertEqual(data["version"], 1)
        self.assertEqual(data["projects"][p.key]["priority"], "high")

    def test_add_from_a_linked_worktree_registers_the_main_checkout(self):
        root = self.kit_only("acme-app")
        wt = self.d / "acme-wt"
        util.run(["git", "-C", str(root), "worktree", "add", "-q", "-b", "w", str(wt)], check=True)
        util.atomic_write(util.config_path(wt), "[project]\n")
        p, _ = R.ensure(wt)
        self.assertEqual(p.root, root.resolve())
        self.assertEqual(p.key, util.project_id(root))

    def test_add_refuses_an_uninitialised_folder_and_a_bad_priority(self):
        with self.assertRaisesRegex(R.RegistryError, "ak init"):
            R.ensure(self.repo("bare"))
        with self.assertRaisesRegex(R.RegistryError, "priority"):
            R.ensure(self.kit_only("acme-app"), "urgent")

    def test_resolve_by_key_name_and_path_and_ambiguity(self):
        a = self.kit_only("acme-app")
        sub = self.d / "other"
        sub.mkdir()
        b = self.kit_only("other/acme-app")
        pa, _ = R.ensure(a)
        pb, _ = R.ensure(b)
        self.assertEqual(R.resolve(pa.key).root, a.resolve())
        self.assertEqual(R.resolve(str(b)).key, pb.key)
        with self.assertRaisesRegex(R.RegistryError, "more than one") as cm:
            R.resolve("ACME-APP")
        self.assertIn(pa.key, str(cm.exception))
        with self.assertRaisesRegex(R.RegistryError, "no registered project"):
            R.resolve("nope")
        R.remove(pb.key)
        self.assertEqual(R.resolve("ACME-APP").key, pa.key)   # case-insensitive name

    def test_remove_forgets_only_the_row(self):
        root = self.kit_only("acme-app")
        R.ensure(root)
        p = R.remove("acme-app")
        self.assertEqual(R.load(), [])
        self.assertTrue(util.config_path(root).is_file())
        self.assertEqual(p.root, root.resolve())

    def test_missing_root_is_marked_never_dropped(self):
        a, b = self.kit_only("acme-app"), self.kit_only("acme-api")
        R.ensure(a)
        R.ensure(b)
        shutil.rmtree(b)
        view = {p.name: p.missing for p in R.load()}
        self.assertEqual(view, {"acme-api": True, "acme-app": False})
        self.assertEqual(len(tomllib.loads(R.path().read_text())["projects"]), 2)
        rc, out, _ = self.ak("projects", "list")
        self.assertIn("missing:", out)
        R.remove("acme-api")
        self.assertEqual([p.name for p in R.load()], ["acme-app"])

    def test_forget_missing_drops_only_the_gone_folders(self):
        a, b, c = self.kit_only("acme-app"), self.kit_only("acme-api"), self.kit_only("acme-web")
        for r in (a, b, c):
            R.ensure(r)
        shutil.rmtree(b)
        shutil.rmtree(c)
        self.assertEqual(sorted(p.name for p in R.forget_missing()), ["acme-api", "acme-web"])
        self.assertEqual([p.name for p in R.load()], ["acme-app"])
        self.assertEqual(R.forget_missing(), [])

    def test_priority_and_pause_keep_other_tables(self):
        root = self.kit_only("acme-app")
        R.ensure(root)
        R.path().write_text(R.path().read_text().replace(
            "version = 1\n", 'version = 1\n\n[home]\nassistant_name = "Asha"\nmax_chats = 6\n'))
        R.set_priority("acme-app", "low")
        R.set_paused("acme-app", True)
        data = tomllib.loads(R.path().read_text())
        self.assertEqual(data["home"], {"assistant_name": "Asha", "max_chats": 6})
        row = next(iter(data["projects"].values()))
        self.assertEqual((row["priority"], row["paused"]), ("low", True))
        with self.assertRaises(R.RegistryError):
            R.set_priority("acme-app", "urgent")

    def test_writers_take_the_lock(self):
        root = self.kit_only("acme-app")
        with util.file_lock(R.lock_path()):
            with self.assertRaises(util.LockTimeout):
                with util.file_lock(R.lock_path(), timeout=0):
                    pass
        # concurrent registrations from separate processes: one row each, nothing lost
        roots = [root] + [self.kit_only(f"p{i}") for i in range(5)]
        procs = [_ensure_in_child(r) for r in roots]
        for pr in procs:
            out, err = pr.communicate(timeout=30)
            self.assertEqual(pr.returncode, 0, err)
        self.assertEqual(sorted(p.name for p in R.load()), sorted(["acme-app"] + [f"p{i}" for i in range(5)]))
        with util.file_lock(R.lock_path()):   # a held lock blocks a writer until released
            late = _ensure_in_child(root)
            time.sleep(0.5)
            self.assertIsNone(late.poll())
        out, err = late.communicate(timeout=30)
        self.assertEqual((late.returncode, out.strip()), (0, "False"), err)

    def test_unparseable_file_is_an_error_not_a_wipe(self):
        R.path().parent.mkdir(parents=True, exist_ok=True)
        R.path().write_text("[[[ nope")
        with self.assertRaisesRegex(R.RegistryError, "does not parse"):
            R.ensure(self.kit_only("acme-app"))
        self.assertEqual(R.path().read_text(), "[[[ nope")
        rc, _, err = self.ak("projects", "list")
        self.assertEqual(rc, 2)
        self.assertIn("does not parse", err)


class JoinTest(Base):
    def test_init_registers_with_the_folder_name_and_reinit_is_a_noop(self):
        root = self.repo("acme-app")
        (root / "package.json").write_text(json.dumps({"name": "@acme/web"}))
        out = self.init(root)
        self.assertTrue(any("Registered in the machine registry" in x for x in out), out)
        [p] = R.load()
        self.assertEqual((p.name, p.priority), ("acme-app", "normal"))
        self.assertEqual(C.load(root).get("project.name"), "acme-app")
        before = R.path().read_text()
        out = self.init(root)
        self.assertFalse(any("Registered" in x for x in out), out)
        self.assertEqual(R.path().read_text(), before)

    def test_init_uses_an_explicit_name(self):
        root = self.repo("acme-app")
        self.init(root, "project.name=Acme Web")
        self.assertEqual([p.name for p in R.load()], ["Acme Web"])
        self.assertEqual(R.resolve("acme web").root, root.resolve())

    def test_doctor_check(self):
        root = self.repo("acme-app")
        self.init(root)

        def rows():
            d = Dr.Doctor(root, C.load(root))
            d.check_tools = lambda: None
            d.run()
            return {c.name: c for c in d.checks}

        self.assertEqual(rows()["registry"].status, "ok")
        R.remove("acme-app")
        c = rows()["registry"]
        self.assertEqual((c.status, c.fix), ("warn", "ak projects add ."))
        self.assertIn("not in the machine registry", c.detail)
        R.path().unlink()
        self.assertEqual(rows()["registry"].status, "warn")

    def test_uninstall_purge_removes_the_row_and_plain_uninstall_keeps_it(self):
        root = self.repo("acme-app")
        other = self.kit_only("acme-api")
        self.init(root)
        R.ensure(other)
        lines: list[str] = []
        self.assertEqual(U.run_uninstall(root, out=lines.append, stop_procs=False), 0)
        self.assertTrue(R.is_registered(root))
        lines.clear()
        self.assertEqual(U.run_uninstall(root, purge=True, out=lines.append, interactive=False, stop_procs=False), 1)
        self.assertIn("row in", "\n".join(lines))
        self.assertTrue(R.is_registered(root))
        lines.clear()
        self.assertEqual(U.run_uninstall(root, purge=True, yes=True, out=lines.append, stop_procs=False), 0)
        self.assertIn("removed this project from the machine registry", "\n".join(lines))
        self.assertEqual([p.name for p in R.load()], ["acme-api"])


class CliTest(Base):
    def test_projects_cli_round_trip_with_board_counts(self):
        a = self.repo("acme-app")
        self.init(a)
        b = self.kit_only("acme-api")
        bd = B.Board(B.kit_state_dir(a))
        bd.add("developer", "one")
        t2 = bd.add("developer", "two")
        bd.claim(t2["id"], "Dev 1")
        t3 = bd.add("developer", "three")
        bd.update(t3["id"], status="review")
        bd.update(bd.add("developer", "four")["id"], status="blocked")
        bd.update(bd.add("developer", "five")["id"], status="done")

        rc, out, err = self.ak("projects", "add", str(b), "--priority", "high")
        self.assertEqual((rc, err), (0, ""))
        self.assertIn("registered acme-api (high)", out)
        self.assertIn("already registered", self.ak("projects", "add", str(b))[1])

        rc, out, _ = self.ak("projects", "list", "--json")
        rows = {r["name"]: r for r in json.loads(out)}
        ra = rows["acme-app"]
        self.assertEqual((ra["open"], ra["in-progress"], ra["blocked"], ra["review"], ra["workers"]), (1, 1, 1, 1, 1))
        self.assertTrue(ra["last"])
        self.assertEqual((rows["acme-api"]["open"], rows["acme-api"]["priority"]), (0, "high"))

        rc, out, _ = self.ak("projects")
        self.assertEqual(rc, 0)
        self.assertIn("NAME", out)
        self.assertIn("acme-app", out)

        self.assertEqual(self.ak("projects", "priority", "acme-app", "low")[0], 0)
        self.assertIn("paused", self.ak("projects", "pause", "acme-app")[1])
        self.assertIn("low (paused)", self.ak("projects", "list")[1])
        self.assertIn("resumed", self.ak("projects", "resume", "acme-app")[1])
        rc, _, err = self.ak("projects", "remove", "nope")
        self.assertEqual(rc, 2)
        self.assertIn("no registered project", err)
        self.assertIn("forgot acme-api", self.ak("projects", "remove", "acme-api")[1])
        self.assertEqual([p.name for p in R.load()], ["acme-app"])
        rc, _, err = self.ak("projects", "add", str(self.repo("bare")))
        self.assertEqual(rc, 2)
        self.assertIn("ak init", err)


if __name__ == "__main__":
    unittest.main()
