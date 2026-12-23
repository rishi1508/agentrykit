import importlib.util
import re
import tomllib
import unittest
from pathlib import Path

from agentrykit import config

ROOT = Path(__file__).resolve().parent.parent
TEMPLATES = ROOT / "agentrykit" / "templates"
DOCS = ["QUICKSTART", "CONFIG", "USER-TYPES", "TOKENS", "SAFETY", "DEMO", "ROLES", "SETTINGS", "MULTI-PROJECT"]
BANNED = re.compile(r"atlas|robin|atlas0|firebase|hindi|[\w.+-]+@[\w-]+\.[a-z]{2,}", re.I)


def _gen():
    spec = importlib.util.spec_from_file_location("gen_docs", ROOT / "tools" / "gen_docs.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class GeneratedTest(unittest.TestCase):
    def test_config_reference_is_current(self):
        gen = _gen()
        msg = "schema changed: run `python3 tools/gen_docs.py` and commit the result"
        self.assertEqual((TEMPLATES / "config.example.toml").read_text(), gen.example(), msg)
        md = (ROOT / "docs" / "CONFIG.md").read_text()
        self.assertEqual(md, gen.config_md(md), msg)

    def test_gen_docs_check_and_unknown_argument(self):
        """gen_docs had no --check and rewrote the files whatever the argument."""
        gen = _gen()
        before = [(p, p.read_text()) for p in (gen.EXAMPLE, gen.CONFIG_MD)]
        self.assertEqual(gen.main(["--check"]), 0)
        self.assertEqual(gen.main(["--whatever"]), 2)
        self.assertEqual([p.read_text() for p, _ in before], [t for _, t in before])
        stale = before[1][1].replace("`project.main_branch`", "`project.main_brunch`", 1)
        gen.CONFIG_MD.write_text(stale)
        try:
            self.assertEqual(gen.main(["--check"]), 1)
            self.assertEqual(gen.CONFIG_MD.read_text(), stale, "--check must not write")
        finally:
            gen.CONFIG_MD.write_text(before[1][1])

    def test_every_key_is_documented(self):
        md = (ROOT / "docs" / "CONFIG.md").read_text()
        from agentrykit import logins
        for key in set(config.SCHEMA) - set(logins.config_keys()[0]):
            self.assertIn(f"`{key}`", md)
        for key in config.ROLE_SCHEMA:
            self.assertIn(f"`roles.<name>.{key}`", md)

    def test_every_key_the_code_reads_is_in_the_schema(self):
        """Second review: 16 keys were read by the code but in neither CONFIG.md nor `ak config keys`."""
        src = "".join(p.read_text() for p in (ROOT / "agentrykit").glob("*.py"))
        read = set(re.findall(r'cfg_get\(\s*\w+,\s*"([a-z_]+\.[a-z_]+)"', src))
        read |= {k for grp in re.findall(r'_num\(\s*\w+(?: or \{\})?,\s*\(([^)]*)\)', src)
                 for k in re.findall(r'"([a-z_]+\.[a-z_]+)"', grp)}
        legacy = {k for k in read if k.startswith("watcher.")}       # older names, read only as a fallback
        missing = sorted(k for k in read - legacy if k not in config.SCHEMA)
        self.assertEqual(missing, [], "read by the code but not in config.SCHEMA (add them, run tools/gen_docs.py)")

    def test_old_browser_slots_name_is_migrated(self):
        tree, _, changes = config.migrate_tree({"limits": {"slots_browser": 2}})
        self.assertEqual(tree["limits"]["browser_slots"], 2)
        self.assertNotIn("slots_browser", tree["limits"])

    def test_example_config_is_valid(self):
        with (TEMPLATES / "config.example.toml").open("rb") as f:
            tree = tomllib.load(f)
        errors, _ = config.validate(tree)
        self.assertEqual(errors, [])


class DocsTest(unittest.TestCase):
    def test_docs_exist_and_are_generic(self):
        files = [ROOT / "README.md"] + [ROOT / "docs" / f"{d}.md" for d in DOCS]
        files += [p for p in TEMPLATES.rglob("*") if p.is_file()]
        for p in files:
            self.assertTrue(p.is_file(), p)
            hit = BANNED.search(p.read_text())
            self.assertIsNone(hit, f"{p.relative_to(ROOT)}: {hit and hit.group(0)}")

    def test_readme_is_short(self):
        intro = (ROOT / "README.md").read_text().split("\n\n")[1]
        self.assertLessEqual(len(intro.strip().splitlines()), 5)

    def test_local_links_resolve(self):
        for p in [ROOT / "README.md", *(ROOT / "docs").glob("*.md")]:
            for target in re.findall(r"\]\(([^)#:]+)(?:#[^)]*)?\)", p.read_text()):
                self.assertTrue((p.parent / target).exists(), f"{p.name} -> {target}")

    def test_answer_examples_parse(self):
        files = list((TEMPLATES / "answers").glob("*.toml"))
        self.assertEqual({f.stem for f in files}, {"solo-dev", "team-lead", "owner", "member"})
        for f in files:
            with f.open("rb") as fh:
                data = tomllib.load(fh)
            self.assertIn(data.get("user_type") or data.get("project", {}).get("user_type"), config.USER_TYPES)

    def test_rules_starter_fits_budget(self):
        from agentrykit.util import estimate_tokens
        text = (TEMPLATES / "rules.md").read_text()
        self.assertLessEqual(estimate_tokens(text), config.SCHEMA["budget.rules_tokens_max"].default)


class InstallTest(unittest.TestCase):
    def test_install_writes_launchers_and_uninstall_removes_them(self):
        import os
        import subprocess
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            env = {**os.environ, "AK_BIN": d}
            subprocess.run(["sh", str(ROOT / "install.sh")], env=env, check=True, capture_output=True)
            out = subprocess.run([os.path.join(d, "ak"), "--version"], capture_output=True, text=True,
                                 cwd=d, env=env)
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertIn("agentrykit", out.stdout)
            Path(d, "other").write_text("x")
            subprocess.run(["sh", str(ROOT / "uninstall.sh")], env=env, check=True, capture_output=True)
            self.assertEqual(sorted(os.listdir(d)), ["other"])


class CapturesTest(unittest.TestCase):
    """docs/captures are written by tools/captures.py from a throwaway board, not by hand."""

    def test_the_generator_runs_and_its_screens_fit(self):
        import sys
        from agentrykit import term
        sys.path.insert(0, str(ROOT / "tools"))
        import captures
        files = captures.render()
        self.assertIn("board-pane-48x24.txt", files)
        for name, text in files.items():
            width = int(name.split("x")[0].rsplit("-", 1)[1]) if "x24" in name else None
            if width:
                for line in text.splitlines():
                    self.assertLessEqual(term.width(line), width, f"{name}: {line}")
            self.assertNotIn("\x1b", text, name)
        joined = "\n".join(files.values())
        self.assertIn("हिन्दी", joined)
        self.assertIn("日本語", joined)
        for name in files:
            self.assertTrue((ROOT / "docs" / "captures" / name).is_file(), f"run tools/captures.py: {name} is missing")


if __name__ == "__main__":
    unittest.main()
