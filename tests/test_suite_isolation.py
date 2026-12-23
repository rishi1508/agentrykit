"""tests/suite_guard.py keeps the suite off the real machine: every test sees an empty state and config dir."""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import registry_guard as G
from agentrykit import profile as P
from agentrykit import registry as R
from agentrykit import util

REPO = Path(__file__).resolve().parent.parent
LEAKY = """
import os, tempfile
from pathlib import Path
from agentrykit import registry as R, util

def test_leaks():
    os.environ["AGENTRYKIT_REGISTRY"] = os.environ["FAKE_REAL"]     # walks around the sandbox
    root = Path(tempfile.mkdtemp()) / "acme"
    (root / util.KIT_DIR).mkdir(parents=True)
    util.config_path(root).write_text('[project]\\nname = "acme-app"\\n')
    R.ensure(root)
"""


class SandboxTest(unittest.TestCase):
    def setUp(self):
        if "PYTEST_CURRENT_TEST" not in os.environ:
            self.skipTest("the sandbox is a pytest fixture (run the suite with python3 -m pytest)")

    def test_default_registry_and_state_are_not_the_users(self):
        real = Path(os.path.expanduser("~"))
        for p in (R.path(), util.xdg_state_home(), util.xdg_config_home()):
            self.assertNotIn(real / ".config", [p, *p.parents])
            self.assertNotIn(real / ".local", [p, *p.parents])

    def test_each_test_starts_with_an_empty_registry(self):
        self.assertFalse(R.path().exists())

    def test_the_outer_registry_and_profile_variables_do_not_reach_a_test(self):
        """`ak home` hands its chats AGENTRYKIT_REGISTRY/PROFILE; a suite run by such a chat must not use them."""
        for k in ("AGENTRYKIT_REGISTRY", "AGENTRYKIT_PROFILE"):
            self.assertNotIn(k, os.environ)
        self.assertNotEqual(R.path(), G.REAL_REGISTRY)
        self.assertNotEqual(P.path().parent, G.REAL_REGISTRY.parent)

    def test_temp_rows_are_the_rows_under_the_temp_dir(self):
        reg = Path(tempfile.mkdtemp()) / "projects.toml"
        self.addCleanup(shutil.rmtree, reg.parent)
        tmp_root = Path(tempfile.gettempdir()) / "tmpabc" / "acme"
        reg.write_text(f'version = 1\n\n[projects.acme-1]\nroot = "{tmp_root}"\n\n[projects.real-2]\nroot = "/srv/real"\n')
        self.assertEqual(G.temp_rows(reg), {"acme-1"})
        self.assertEqual(G.temp_rows(reg.with_name("none.toml")), set())

    def test_the_guard_fails_a_test_that_writes_the_real_registry(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        for name in ("conftest.py", "suite_guard.py"):
            shutil.copy(Path(__file__).with_name(name), d / name)
        shutil.copy(Path(G.__file__), d / "registry_guard.py")
        (d / "test_leaky.py").write_text(LEAKY)
        fake_real = d / "real" / "projects.toml"
        env = {**os.environ, "PYTHONPATH": str(REPO), "AGENTRYKIT_REGISTRY": str(fake_real), "FAKE_REAL": str(fake_real)}
        r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(d)], cwd=d, env=env,
                           capture_output=True, text=True, timeout=120)
        self.assertNotEqual(r.returncode, 0, r.stdout)
        self.assertIn("registered temp projects in the real registry", r.stdout)
        self.assertIn("test_leaky.py::test_leaks", r.stdout)


REACHES = """
import os, subprocess
from pathlib import Path
REAL = Path(os.environ["REAL"])

def quietly(f):                      # the kit often swallows an error: the test must fail all the same
    try: f()
    except Exception: pass

def test_env():
    assert "AGENTRYKIT_HOME" not in os.environ and "AGENTRYKIT_STATE_DIR" not in os.environ
    assert not os.environ["TMUX_TMPDIR"].startswith(str(REAL)) and "TMUX" not in os.environ

def test_types_into_the_real_tmux():
    quietly(lambda: subprocess.run(["tmux", "send-keys", "-t", "%1", "hello"], env={**os.environ, "TMUX_TMPDIR": str(REAL)}))

def test_writes_the_real_home():
    quietly(lambda: (REAL / "state/agentrykit/_home/x").write_text("x"))

def test_deletes_a_real_file():
    quietly(lambda: (REAL / "state/agentrykit/_home/keep").unlink())

def test_writes_the_real_settings():
    quietly(lambda: (REAL / "config/agentrykit/profile.toml").write_text("x"))

def test_messages_a_real_chat():
    import socket
    quietly(lambda: socket.socket(socket.AF_UNIX).connect("/run/user/0/cc-socks/none.sock"))
"""


class OutsideTheFolderTest(unittest.TestCase):
    """Test files that sit beside the kit, not under tests/, get the same protection. Run against a made-up "real"
    machine in a temp folder, with a chat's variables pointing at it."""

    def run_(self, *plugin):
        d = Path(tempfile.mkdtemp(prefix="akt-", dir="/tmp"))
        self.addCleanup(shutil.rmtree, d, True)
        real, kit = d / "real", d / "work/kit"
        (real / "state/agentrykit/_home").mkdir(parents=True)
        (real / "config/agentrykit").mkdir(parents=True)
        (real / "state/agentrykit/_home/keep").write_text("")
        (kit / "tests").mkdir(parents=True)
        for name in ("conftest.py", "suite_guard.py", "registry_guard.py"):
            shutil.copy(Path(__file__).with_name(name), kit / "tests" / name)
        (d / "work/addon/tests").mkdir(parents=True)
        (d / "work/addon/tests/test_reaches.py").write_text(REACHES)
        env = {**os.environ, "PYTHONPATH": f"{REPO}:{kit / 'tests'}", "REAL": str(real), "TMUX_TMPDIR": str(real),
               "XDG_STATE_HOME": str(real / "state"), "XDG_CONFIG_HOME": str(real / "config"),
               "AGENTRYKIT_HOME": str(real / "state/agentrykit/_home"), "AGENTRYKIT_STATE_DIR": str(real / "state/agentrykit/p")}
        r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *plugin,
                            str(d / "work/addon/tests")], cwd=kit, env=env, capture_output=True, text=True, timeout=120)
        return r.stdout, real

    def test_every_reach_is_refused_and_fails_its_test_by_name(self):
        for plugin in (("-p", "suite_guard"), ("-p", "conftest")):
            with self.subTest(plugin=plugin):
                out, real = self.run_(*plugin)
                for name in ("types_into_the_real_tmux", "writes_the_real_home", "deletes_a_real_file",
                             "writes_the_real_settings", "messages_a_real_chat"):
                    self.assertIn(f"test_{name} reached for the real machine", out)
                self.assertNotIn("test_env reached", out)
                self.assertIn("6 passed", out)          # each body ran to its end; the guard's teardown failed it
                self.assertIn("5 errors", out)
                self.assertEqual([p.name for p in (real / "state/agentrykit/_home").iterdir()], ["keep"])
                self.assertEqual(list((real / "config/agentrykit").iterdir()), [])
                self.assertFalse(list(real.glob("tmux-*")))


if __name__ == "__main__":
    unittest.main()
