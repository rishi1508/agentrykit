"""Repo hygiene a public project needs: licence, changelog, security policy, CI,
packaging metadata that builds a complete wheel, and a stated platform support."""
import fnmatch
import re
import tomllib
import unittest
from pathlib import Path

import agentrykit

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "agentrykit"


def _read(name: str) -> str:
    f = ROOT / name
    return f.read_text() if f.is_file() else ""


def _pyproject() -> dict:
    with (ROOT / "pyproject.toml").open("rb") as fh:
        return tomllib.load(fh)


class LicenceTest(unittest.TestCase):
    def test_licence_file_is_mit(self):
        text = _read("LICENSE")
        self.assertIn("MIT License", text)
        self.assertIn("Permission is hereby granted, free of charge", text)
        self.assertRegex(text, r"Copyright \(c\) \d{4} ")

    def test_pyproject_names_the_licence_and_ships_the_file(self):
        project = _pyproject()["project"]
        self.assertEqual(project.get("license"), "MIT")
        self.assertIn("LICENSE", project.get("license-files", []))


class PackagingTest(unittest.TestCase):
    def test_build_backend_is_declared(self):
        build = _pyproject().get("build-system", {})
        self.assertEqual(build.get("build-backend"), "setuptools.build_meta")
        self.assertTrue(any(r.startswith("setuptools") for r in build.get("requires", [])))

    def test_metadata_says_what_it_is_and_where_it_runs(self):
        project = _pyproject()["project"]
        self.assertEqual(project.get("readme"), "README.md")
        classifiers = project.get("classifiers", [])
        self.assertIn("Operating System :: POSIX :: Linux", classifiers)
        self.assertFalse([c for c in classifiers if "Windows" in c], "Windows is not supported")
        self.assertFalse([c for c in classifiers if c.startswith("License ::")],
                         "a licence classifier clashes with the SPDX `license` field")
        self.assertTrue(project.get("keywords"))

    def test_versions_agree(self):
        self.assertEqual(_pyproject()["project"]["version"], agentrykit.__version__)

    def test_only_the_kit_is_packaged(self):
        """tests/, bench/ and tools/ sit beside the package; auto-discovery would refuse or ship them."""
        packages = _pyproject()["tool"]["setuptools"].get("packages", [])
        self.assertIn("agentrykit", packages)
        self.assertEqual([p for p in packages if p.split(".")[0] != "agentrykit"], [])
        dirs = {"agentrykit"} | {"agentrykit." + d.relative_to(PKG).as_posix().replace("/", ".")
                                 for d in PKG.rglob("*") if d.is_dir() and d.name != "__pycache__"}
        self.assertEqual(sorted(packages), sorted(dirs), "name every directory, or the build warns and may drop it")

    def test_every_data_file_is_in_the_wheel(self):
        """A pipx install has no checkout to fall back on: every role and template must match package-data."""
        globs = _pyproject()["tool"]["setuptools"]["package-data"]["agentrykit"]
        data = [f.relative_to(PKG).as_posix() for f in PKG.rglob("*")
                if f.is_file() and f.suffix not in (".py", ".pyc")]
        self.assertTrue(data)
        missed = [d for d in data
                  if not any(d.count("/") == g.count("/") and fnmatch.fnmatch(d, g) for g in globs)]
        self.assertEqual(missed, [])


class ProjectFilesTest(unittest.TestCase):
    def test_changelog_has_the_current_version(self):
        text = _read("CHANGELOG.md")
        self.assertRegex(text, rf"(?m)^## \[?{re.escape(agentrykit.__version__)}\]?")
        self.assertIn("Unreleased", text)

    def test_security_policy_says_how_to_report_privately(self):
        text = _read("SECURITY.md")
        self.assertRegex(text, r"(?i)report")
        self.assertRegex(text, r"(?i)private")
        self.assertRegex(text, r"(?i)do not open a public issue")
        self.assertIn("docs/SAFETY.md", text)

    def test_ci_runs_pytest_on_push_and_pull_request(self):
        text = _read(".github/workflows/ci.yml")
        self.assertRegex(text, r"(?m)^\s+push:")
        self.assertRegex(text, r"(?m)^\s+pull_request:")
        self.assertIn("python -m pytest", text)
        self.assertIn("ubuntu", text)
        self.assertIn('"3.11"', text)
        self.assertNotRegex(text, r"(?i)twine|pypi|upload", "CI must not publish")

    def test_readme_states_platform_support(self):
        text = _read("README.md")
        self.assertRegex(text, r"(?m)^## Platform support")
        section = text.split("## Platform support", 1)[-1].split("\n## ", 1)[0]
        for word in ("Linux", "macOS", "Windows", "pipx"):
            self.assertIn(word, section)
        self.assertRegex(section, r"(?i)not supported")
        self.assertRegex(section, r"(?i)partial")


if __name__ == "__main__":
    unittest.main()


class WindowsTest(unittest.TestCase):
    """On Windows the launcher says so in one line, not a ModuleNotFoundError."""

    def run_as(self, setup: str, entry: str):
        import subprocess
        import sys
        code = f"import sys, runpy; {setup}; sys.argv = ['ak', 'status']; {entry}"
        return subprocess.run([sys.executable, "-c", code], cwd="/", capture_output=True, text=True,
                              env={"PYTHONPATH": str(ROOT), "PATH": "/usr/bin:/bin"})

    def test_windows_gets_one_clear_line(self):
        for setup in ("sys.platform = 'win32'", "sys.modules['fcntl'] = None; sys.modules['termios'] = None",
                      "sys.platform = 'win32'; sys.modules['fcntl'] = None; sys.modules['termios'] = None"):
            for entry in ("runpy.run_module('agentrykit', run_name='__main__')",
                          "from agentrykit.cli import main; sys.exit(main())"):
                with self.subTest(setup=setup, entry=entry):
                    r = self.run_as(setup, entry)
                    self.assertNotEqual(r.returncode, 0)
                    self.assertNotIn("Traceback", r.stderr)
                    self.assertIn("Linux and macOS", r.stderr)
                    self.assertIn("WSL", r.stderr)
                    self.assertEqual(len(r.stderr.strip().splitlines()), 1, r.stderr)
