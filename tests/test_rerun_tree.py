"""The gate's flake re-run tests the merged tree, as the gate does: a gate `python3 -m pytest` puts the tree
first on sys.path, a bare `pytest` entry point imports the installed package, so a real failure passed when re-run
and landed as a flake. The targeted_test fallback now runs pytest in the gate's form; ak doctor warns when they
differ."""
import importlib.util
import os
import tempfile
import unittest
from pathlib import Path

from agentrykit import config as C
from agentrykit import doctor as D
from agentrykit import merge
from agentrykit._ccommon import load_config, state_dir
from c_helpers import TempRepo


class RerunFormTest(unittest.TestCase):
    def cmd(self, gate, targeted, rerun=""):
        return merge.rerun_command({"commands": {"gate": gate, "targeted_test": targeted, "gate_rerun": rerun}},
                                   ["a.py::t"])

    def test_targeted_test_takes_the_gates_pytest_form(self):
        self.assertEqual(self.cmd("python3 -m pytest -q", "pytest -q {files}"), "python3 -m pytest -q a.py::t")
        self.assertEqual(self.cmd("uv run python -m pytest", "uv run pytest {files}"), "uv run python -m pytest a.py::t")
        self.assertEqual(self.cmd("python3 -m pytest", "python3 -m pytest {files}"), "python3 -m pytest a.py::t")

    def test_unchanged_when_the_gate_is_not_python_m_pytest(self):
        self.assertEqual(self.cmd("make test", "pytest -q {files}"), "pytest -q a.py::t")
        self.assertEqual(self.cmd("pytest -q", "pytest -q {files}"), "pytest -q a.py::t")

    def test_an_explicit_gate_rerun_is_left_as_set(self):
        self.assertEqual(self.cmd("python3 -m pytest", "pytest {files}", "pytest -x {tests}"), "pytest -x a.py::t")


@unittest.skipUnless(importlib.util.find_spec("pytest"), "needs pytest")
class RerunSeesTheTreeTest(unittest.TestCase):
    """The tree's kmod differs from the 'installed' one (on PYTHONPATH): the test fails on the tree's code, passes on
    the installed code. The re-run must see the tree's, so the red stands (no flake)."""

    def setUp(self):
        self.out = tempfile.TemporaryDirectory()
        out = Path(self.out.name)
        self._env = {k: os.environ.get(k) for k in ("XDG_DATA_HOME", "PYTHONPATH")}
        os.environ["XDG_DATA_HOME"] = str(out / "data")
        inst = out / "site"
        inst.mkdir()
        (inst / "kmod.py").write_text('V = "old"\n')
        os.environ["PYTHONPATH"] = str(inst)
        self.r = TempRepo('[project]\nname = "acme"\n[commands]\ngate = "python3 -m pytest -q"\n'
                          'targeted_test = "pytest -q {files}"\n[merge]\nflake_reruns = 1\n')
        self.root = self.r.root
        (self.root / "kmod.py").write_text('V = "new"\n')
        (self.root / "tests").mkdir(exist_ok=True)
        (self.root / "tests" / "test_k.py").write_text('import kmod\n\n\ndef test_v():\n    assert kmod.V == "old"\n')

    def tearDown(self):
        self.r.cleanup()
        for k, v in self._env.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        self.out.cleanup()

    def test_a_real_failure_in_the_tree_is_not_a_flake(self):
        cfg = load_config(self.root)
        logs = state_dir(self.root) / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        log = logs / "gate.log"
        rc, _ = merge.gate_run(cfg, self.root, merge.cfg_get(cfg, "commands.gate", ""), self.root, 5, log)
        self.assertNotEqual(rc, 0)                                  # the gate sees the tree: red
        self.assertIn("FAILED tests/test_k.py::test_v", log.read_text())
        self.assertEqual(merge.rerun_failed(cfg, self.root, self.root, log, logs / "gate-rerun", 5), [])


class DoctorFormTest(unittest.TestCase):
    def lines(self, toml):
        r = TempRepo(toml)
        try:
            d = D.Doctor(r.root, C.load(r.root))
            d.check_commands()
            return [c for c in d.checks if c.name in ("commands.targeted_test", "commands.gate_rerun")]
        finally:
            r.cleanup()

    def test_warns_when_targeted_test_runs_bare_pytest_and_the_gate_python_m(self):
        got = self.lines('[commands]\ngate = "python3 -m pytest -q"\ntargeted_test = "pytest -q {files}"\n')
        self.assertEqual([(c.name, c.status) for c in got], [("commands.targeted_test", "warn")])
        self.assertIn("python3 -m pytest -q {files}", got[0].fix)

    def test_quiet_when_the_forms_match(self):
        self.assertEqual(self.lines('[commands]\ngate = "python3 -m pytest -q"\n'
                                    'targeted_test = "python3 -m pytest -q {files}"\n'), [])
        self.assertEqual(self.lines('[commands]\ngate = "pytest -q"\ntargeted_test = "pytest -q {files}"\n'), [])


if __name__ == "__main__":
    unittest.main()
