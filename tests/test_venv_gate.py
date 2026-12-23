"""`ak init` uses the project's virtualenv for the gate, and a failing init gate names its cause."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_detect import StackTest  # noqa: E402
from test_init import Base, make_repo  # noqa: E402

from agentrykit import detect as D  # noqa: E402
from agentrykit import init_wizard as W  # noqa: E402

PYPROJECT = '[project]\nname = "acme-app"\n[project.optional-dependencies]\ndev = ["pytest"]\n'


def fake_venv(root: Path, name: str = ".venv") -> Path:
    b = root / name / "bin"
    b.mkdir(parents=True)
    (b / "python").write_text("#!/bin/sh\n")
    return root / name


class UseVenvTest(unittest.TestCase):
    def test_rewrites_python_tools_to_the_absolute_venv(self):
        v = Path("/srv/acme/.venv")
        py = "/srv/acme/.venv/bin/python"
        cases = {
            "pytest -q": f"{py} -m pytest -q",
            "pytest -q {files}": f"{py} -m pytest -q {{files}}",
            "python3 -m compileall -q .": f"{py} -m compileall -q .",
            "make lint && pytest -q": f"make lint && {py} -m pytest -q",
            ".venv/bin/python -m pytest": f"{py} -m pytest",
            "./venv/bin/pytest": "/srv/acme/venv/bin/pytest",
            "make test": "make test",
            "uv run pytest": "uv run pytest",
            "ruff check .": "ruff check .",          # no ruff in this venv: left alone
        }
        for cmd, want in cases.items():
            with self.subTest(cmd):
                self.assertEqual(D.use_venv(cmd, v), want)

    def test_paths_with_spaces_are_quoted(self):
        self.assertEqual(D.use_venv("pytest", Path("/a b/.venv")), "'/a b/.venv/bin/python' -m pytest")


class DetectVenvTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def repo(self, name, files):
        root = self.base / name
        root.mkdir()
        for rel, text in files.items():
            (root / rel).write_text(text)
        return root

    def test_dot_venv_and_venv_are_found_and_used_with_absolute_paths(self):
        for name in (".venv", "venv"):
            with self.subTest(name):
                root = self.repo("r" + name, {"pyproject.toml": PYPROJECT})
                v = fake_venv(root, name).resolve()
                det = D.detect_all(root, None, self.base, StackTest.machine())
                self.assertEqual(det.value("commands.gate"), f"{v}/bin/python -m pytest -q")
                self.assertEqual(det.value("commands.test"), f"{v}/bin/python -m pytest -q")
                self.assertEqual(det.value("commands.targeted_test"), f"{v}/bin/python -m pytest -q {{files}}")
                self.assertTrue(any("virtualenv" in n for n in det.notes), det.notes)
                self.assertFalse(any("No install step" in n for n in det.notes), det.notes)

    def test_no_venv_or_uv_keeps_the_plain_commands(self):
        root = self.repo("plain", {"pyproject.toml": PYPROJECT})
        self.assertEqual(D.detect_all(root, None, self.base, StackTest.machine()).value("commands.gate"), "pytest -q")
        uv = self.repo("uv", {"pyproject.toml": PYPROJECT, "uv.lock": ""})
        fake_venv(uv)
        self.assertEqual(D.detect_all(uv, None, self.base, StackTest.machine()).value("commands.gate"),
                         "uv run pytest -q")


class FailureCauseTest(unittest.TestCase):
    def test_the_top_missing_module_and_a_pip_fix(self):
        log = "$ ( pytest -q )\n" + "E   ModuleNotFoundError: No module named 'pypdf'\n" * 55 \
              + "E   ModuleNotFoundError: No module named 'yaml'\n55 errors\n"
        cause, fix = D.gate_failure_cause(log)
        self.assertEqual(cause, "ModuleNotFoundError: No module named 'pypdf' (55 times)")
        self.assertEqual(fix, "python3 -m pip install pypdf  (or add it to the project's dependencies)")
        self.assertIn("pip install PyYAML", D.gate_failure_cause("ModuleNotFoundError: No module named 'yaml.x'")[1])

    def test_a_venv_that_has_it_gets_the_gate_command(self):
        with tempfile.TemporaryDirectory() as d:
            v = fake_venv(Path(d)).resolve()
            cause, fix = D.gate_failure_cause("ModuleNotFoundError: No module named 'pypdf'", Path(d), "pytest -q")
            self.assertIn(f"ak config set commands.gate '{v}/bin/python -m pytest -q'", fix)

    def test_a_relative_path_missing_in_the_fresh_checkout(self):
        cause, fix = D.gate_failure_cause("$ ( .venv/bin/python -m pytest )\n"
                                          "bash: line 1: .venv/bin/python: No such file or directory\n")
        self.assertEqual(cause, "bash: line 1: .venv/bin/python: No such file or directory")
        self.assertIn("absolute path", fix)

    def test_otherwise_the_last_error_line(self):
        self.assertEqual(D.gate_failure_cause("$ make\nok\nmake: *** [test] Error 2\ndone\n"),
                         ("make: *** [test] Error 2", ""))


class InitPrintsCauseTest(Base):
    def test_a_failing_gate_prints_the_cause_and_fix_not_only_the_log(self):
        root = make_repo(self.d / "acme-app", {"pyproject.toml": PYPROJECT})
        log = self.d / "init-gate.log"
        log.write_text("$ ( pytest -q )\n" + "ModuleNotFoundError: No module named 'pypdf'\n" * 3)

        def verify(root, setup, gate, timeout):
            return "fail", 1.0, str(log)
        self.assertEqual(self.init(root, yes=True, verify=verify), 0, self.out)
        self.assertIn("cause: ModuleNotFoundError: No module named 'pypdf' (3 times)", self.out)
        self.assertIn("fix: python3 -m pip install pypdf", self.out)
        self.assertIn(str(log), self.out)


class RealVenvGateTest(unittest.TestCase):
    """A fixture repo whose module lives only in its untracked .venv: the gate runs in a fresh worktree."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "acme-app"
        self.env = mock.patch.dict(os.environ, {"AGENTRYKIT_STATE_DIR": str(Path(self.tmp.name) / "state")})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_detected_gate_passes_with_the_venv_and_fails_without(self):
        make_repo(self.root, {"pyproject.toml": PYPROJECT, ".gitignore": ".venv/\n",
                              "tests/conftest.py": "", "check.py": "import acmeonlyinvenv\n"})
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(self.root / ".venv")], check=True)
        site = subprocess.run([str(self.root / ".venv/bin/python"), "-c", "import sysconfig;print(sysconfig.get_paths()['purelib'])"],
                              capture_output=True, text=True, check=True).stdout.strip()
        Path(site, "acmeonlyinvenv.py").write_text("")
        det = D.detect_all(self.root, None, Path(self.tmp.name), StackTest.machine())
        gate = det.value("commands.gate").replace("-m pytest -q", "check.py")   # no pytest needed in the venv
        self.assertTrue(gate.startswith(str((self.root / ".venv").resolve())), gate)
        self.assertEqual(D.verify_gate(self.root, "", gate, 1)[0], "pass")
        st, _, log = D.verify_gate(self.root, "", "python3 check.py", 1)
        self.assertEqual(st, "fail")
        cause, fix = D.gate_failure_cause(Path(log).read_text(), self.root, "python3 check.py")
        self.assertEqual(cause, "ModuleNotFoundError: No module named 'acmeonlyinvenv'")
        self.assertIn("ak config set commands.gate", fix)
        self.assertIn(".venv/bin/python check.py", fix)


if __name__ == "__main__":
    unittest.main()
