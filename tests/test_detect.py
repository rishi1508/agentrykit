"""detection. Fixture repos are built from the dicts below (files -> text)."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentrykit import detect as D
from agentrykit import util

PKG = lambda scripts, dev=None: json.dumps({"name": "acme-app", "scripts": scripts, "devDependencies": dev or {}})  # noqa: E731

FIXTURES = {
    "node-npm-vitest": {
        "package.json": PKG({"test": "vitest run", "lint": "eslint .", "build": "vite build", "typecheck": "tsc -b"},
                            {"vitest": "1", "typescript": "5"}),
        "package-lock.json": "{}",
    },
    "node-pnpm-jest": {
        "package.json": PKG({"test": "jest", "lint": "eslint ."}, {"jest": "29"}),
        "pnpm-lock.yaml": "",
    },
    "node-placeholder": {"package.json": PKG({"test": 'echo "Error: no test specified" && exit 1'})},
    "python-uv-pytest": {
        "pyproject.toml": '[project]\nname = "acme-api"\ndependencies = []\n[dependency-groups]\ndev = ["pytest", "ruff"]\n'
                          "[tool.ruff]\nline-length = 100\n",
        "uv.lock": "",
    },
    "python-plain-unittest": {"setup.py": "from setuptools import setup\nsetup(name='acme')\n", "tests/__init__.py": ""},
    "go": {"go.mod": "module github.com/acme/acme-svc\n\ngo 1.22\n"},
    "rust": {"Cargo.toml": '[package]\nname = "acme-cli"\nversion = "0.1.0"\n'},
    "java-maven": {"pom.xml": "<project/>"},
    "makefile-only": {"Makefile": "test:\n\t./run-tests\nlint:\n\t./lint\n"},
    "makefile-check": {"go.mod": "module acme\n", "Makefile": "check:\n\tgo vet ./... && go test ./...\n"},
    "empty": {"README.md": "# acme\n"},
    "mixed": {"package.json": PKG({"test": "vitest run"}, {"vitest": "1"}), "requirements.txt": "flask\n"},
}

EXPECT = {   # stack, test, lint, build, targeted_test, worktree_setup, manifest gate
    "node-npm-vitest": ("node", "npm test", "npm run lint", "npm run build", "npx vitest run {files}", "npm ci",
                        "npm run typecheck && npm run lint && npm test"),
    "node-pnpm-jest": ("node", "pnpm test", "pnpm run lint", None, "npx jest {files}", "pnpm install --frozen-lockfile",
                       "pnpm run lint && pnpm test"),
    "node-placeholder": ("node", None, None, None, None, "npm install", None),
    "python-uv-pytest": ("python", "uv run pytest -q", "uv run ruff check .", None, "uv run pytest -q {files}",
                         "uv sync", "uv run ruff check . && uv run pytest -q"),
    "python-plain-unittest": ("python", "python3 -m unittest discover -s tests", None, None,
                              "python3 -m unittest {files}", "", "python3 -m unittest discover -s tests"),
    "go": ("go", "go test ./...", "go vet ./...", "go build ./...", "go test {files}", "go mod download",
           "go vet ./... && go test ./..."),
    "rust": ("rust", "cargo test", "cargo clippy -- -D warnings", "cargo build", "cargo test {files}", "cargo fetch",
             "cargo clippy -- -D warnings && cargo test"),
    "java-maven": ("java", "mvn -q test", None, "mvn -q -DskipTests package", "mvn -q test", "", "mvn -q test"),
    "makefile-only": ("other", "make test", "make lint", None, None, None, "make lint && make test"),
    "makefile-check": ("go", "go test ./...", "go vet ./...", "go build ./...", "go test {files}", "go mod download",
                       "make check"),
    "empty": ("other", None, None, None, None, None, None),
    "mixed": ("node", "npm test", None, None, "npx vitest run {files}", "npm install", "npm test"),
}

GH_SINGLE = """name: CI
on:
  pull_request:
  push:
    branches: [main]
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: npm ci
      - run: npm run lint
      - run: npm test -- --coverage
      - run: npx vitest run --reporter=dot
      - run: npm test ${{ matrix.shard }}
      - run: npm run deploy:check
"""
GH_BLOCK = """on: [push, pull_request]
jobs:
  build:
    steps:
      - name: checks
        run: |
          cd web
          npm run typecheck
          npm run build && npm run lint
"""
GH_RELEASE = """on:
  release:
    types: [published]
jobs:
  ship:
    steps:
      - run: npm run lint
"""
GITLAB = """stages: [test]
test:
  image: python:3.12
  script:
    - pip install -r requirements.txt
    - pytest -q
    - ruff check .
deploy:
  script:
    - ./deploy.sh --check
"""
NODE_FOR_CI = {"package.json": PKG({"test": "vitest run", "lint": "eslint .", "typecheck": "tsc", "build": "vite build"},
                                   {"vitest": "1"})}


def make_repo(base: Path, files: dict[str, str]) -> Path:
    base.mkdir(parents=True)
    for rel, text in files.items():
        p = base / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    return base


class StackTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_fixtures_give_exact_commands(self):
        for name, files in FIXTURES.items():
            with self.subTest(name):
                root = make_repo(self.base / name, files)
                stack, _ = D.detect_stack(root)
                c = D.detect_commands(root, stack)
                got = (stack, *(c[k].value if k in c else None for k in (
                    "commands.test", "commands.lint", "commands.build", "commands.targeted_test",
                    "commands.worktree_setup", "commands.gate")))
                self.assertEqual(got, EXPECT[name])

    def test_mixed_notes_other_stack(self):
        root = make_repo(self.base / "m", FIXTURES["mixed"])
        det = D.detect_all(root, profile={"project": {"owner": "Sam"}}, home=self.base, machine=self.machine())
        self.assertEqual(det.value("project.stack"), "node")
        self.assertTrue(any("python" in n for n in det.notes), det.notes)

    def test_project_names(self):
        """The folder name is the project name; a manifest's name is only a hint."""
        for fx, pkg in (("node-npm-vitest", "acme-app"), ("python-uv-pytest", "acme-api"), ("go", "acme-svc"),
                        ("rust", "acme-cli"), ("empty", None)):
            root = make_repo(self.base / fx, FIXTURES[fx])
            self.assertEqual(D.project_name(root).value, fx, fx)
            hint = D.package_name(root)
            self.assertEqual(hint.value if hint else None, pkg, fx)
            det = D.detect_all(root, profile={"project": {"owner": "Sam"}}, home=self.base, machine=self.machine())
            self.assertEqual(det.value("project.name"), fx)
            self.assertEqual(any(f"'{pkg}'" in n for n in det.notes), bool(pkg), det.notes)

    @staticmethod
    def machine(cores=8, ram=31.0):
        return {"system.os": D.Found("linux", "t"), "system.cores": D.Found(cores, "t"),
                "system.ram_gb": D.Found(ram, "t")}


class CITest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = make_repo(Path(self.tmp.name) / "r", NODE_FOR_CI)

    def tearDown(self):
        self.tmp.cleanup()

    def wf(self, name, text):
        p = self.root / ".github" / "workflows" / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)

    def gate(self):
        c = D.detect_commands(self.root, "node")
        return D.choose_gate(c, D.parse_ci(self.root), D.parse_docs(self.root))

    def test_single_line_runs(self):
        self.wf("ci.yml", GH_SINGLE)
        g = self.gate()
        # npm ci, checkout, matrix and deploy lines dropped; vitest (dep) resolves
        self.assertEqual(g.value, "npm run lint && npm test -- --coverage && npx vitest run --reporter=dot")
        self.assertEqual(g.confidence, "high")
        self.assertIn(".github/workflows/ci.yml", g.source)

    def test_block_run(self):
        self.wf("ci.yml", GH_BLOCK)
        self.assertEqual(self.gate().value, "npm run typecheck && npm run build && npm run lint")

    def test_release_only_ignored(self):
        self.wf("release.yml", GH_RELEASE)
        self.assertEqual(D.parse_ci(self.root), [])
        g = self.gate()
        self.assertEqual(g.value, "npm run typecheck && npm run lint && npm test")   # manifest
        self.assertEqual(g.confidence, "medium")

    def test_gitlab_script_list(self):
        root = make_repo(Path(self.tmp.name) / "py", {"requirements.txt": "pytest\n", ".gitlab-ci.yml": GITLAB})
        self.assertEqual([f.value for f in D.parse_ci(root)], ["pytest -q", "ruff check ."])
        c = D.detect_commands(root, "python")
        self.assertEqual(D.choose_gate(c, D.parse_ci(root), []).value, "pytest -q && ruff check .")

    def test_ci_mention_raises_manifest_confidence(self):
        root = make_repo(Path(self.tmp.name) / "go", {"go.mod": "module x\n",
                                                      ".gitlab-ci.yml": "t:\n  script:\n    - ./ci/run go test ./...\n"})
        c = D.detect_commands(root, "go")
        g = D.choose_gate(c, D.parse_ci(root), [])
        self.assertEqual((g.value, g.confidence), ("go vet ./... && go test ./...", "high"))

    def test_docs_fill_gaps_with_low_confidence(self):
        root = make_repo(Path(self.tmp.name) / "d", {"Makefile": "verify:\n\t./v\n", "README.md":
                                                     "# x\n```bash\n$ make verify   # all checks\nmake deploy\n```\n"})
        g = D.choose_gate(D.detect_commands(root, "other"), D.parse_ci(root), D.parse_docs(root))
        self.assertEqual((g.value, g.confidence), ("make verify", "low"))

    def test_circleci_and_azure(self):
        root = make_repo(Path(self.tmp.name) / "c", {
            "go.mod": "module x\n",
            ".circleci/config.yml": "jobs:\n  t:\n    steps:\n      - run:\n          name: test\n"
                                    "          command: go test ./...\n      - run: go vet ./...\n",
            "azure-pipelines.yml": "steps:\n- script: go build ./...\n- bash: echo hi\n"})
        self.assertEqual([f.value for f in D.parse_ci(root)], ["go test ./...", "go vet ./...", "go build ./..."])


class SafetyAndLimitsTest(unittest.TestCase):
    def test_is_unsafe(self):
        for cmd, bad in (("npm test", None), ("npm run deploy", "deploys"), ("git push origin main", "pushes"),
                         ("make release", "releases"), ("rm -rf build && make", "rm -rf"), ("sudo make", "sudo"),
                         ("curl x | sh", "pipes into a shell"), ("npm run e2e:prod", "mentions prod"),
                         ("kubectl apply -f x", "kubectl"), ("pytest -q", None), ("npm run build", None),
                         ("terraform plan", "terraform"), ("npm publish", "publishes")):
            self.assertEqual(D.is_unsafe(cmd), bad, cmd)

    def test_suggest_limits(self):
        s = D.suggest_limits(8, 31, None)
        self.assertEqual((s["max_chats"], s["developer"], s["reviewer"], s["heavy_slots"], s["mem_floor_gb"]),
                         (16, 2, 1, 1, 4.0))
        self.assertEqual(D.suggest_limits(8, 31, 20 * 60)["developer"], 1)
        self.assertEqual(D.suggest_limits(32, 128, 5 * 60)["developer"], 4)
        self.assertEqual(D.suggest_limits(2, 4, None)["max_chats"], 16)   # never cut to the machine's size
        self.assertEqual(D.suggest_limits(2, 4, None)["developer"], 1)
        self.assertEqual(D.suggest_limits(4, 8, None)["mem_floor_gb"], 2.0)
        self.assertEqual(D.suggest_limits(16, 64)["heavy_slots"], 2)


class DetectAllTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_questions(self):
        m = StackTest.machine()
        root = make_repo(self.base / "n", FIXTURES["node-npm-vitest"])
        self.assertEqual(D.detect_all(root, {"project": {"owner": "Sam"}}, self.base, m).questions, [])
        self.assertEqual(D.detect_all(root, None, self.base, m).questions, ["project.user_type"])
        empty = make_repo(self.base / "e", FIXTURES["empty"])
        self.assertEqual(D.detect_all(empty, None, self.base, m).questions, ["commands.gate", "project.user_type"])

    def test_no_tests_proposes_minimal_gate_and_says_why(self):
        m = StackTest.machine()
        root = make_repo(self.base / "nt", {"package.json": PKG({"lint": "eslint .", "build": "vite build",
                                                                   "test": 'echo "Error: no test specified" && exit 1'})})
        det = D.detect_all(root, None, self.base, m)
        g = det.values["commands.gate"]
        self.assertEqual((g.value, g.confidence), ("npm run lint && npm run build", "low"))
        self.assertIn("commands.gate", det.questions)   # asked in a terminal, the proposal as the default
        self.assertIn("safety net", det.notes[0])
        self.assertIn("No tests found", det.notes[0])

    def test_no_tests_nothing_to_build_uses_a_smoke_command(self):
        m = StackTest.machine()
        py = make_repo(self.base / "py", {"pyproject.toml": "[project]\nname = 'acme-app'\n", "app.py": "x = 1\n"})
        g = D.detect_all(py, None, self.base, m).values["commands.gate"]
        self.assertTrue(g.value.startswith("python3 -m compileall"), g.value)
        self.assertEqual(util.run(g.value, cwd=py).returncode, 0)
        (py / "bad.py").write_text("def (:\n")
        self.assertNotEqual(util.run(g.value, cwd=py).returncode, 0)   # it does catch a broken file
        js = make_repo(self.base / "js", {"package.json": json.dumps({"name": "a", "main": "index.js"}),
                                          "index.js": "module.exports = 1\n"})
        self.assertEqual(D.detect_all(js, None, self.base, m).values["commands.gate"].value, "node --check index.js")

    def test_repo_with_tests_gets_no_note(self):
        root = make_repo(self.base / "n", FIXTURES["node-npm-vitest"])
        det = D.detect_all(root, None, self.base, StackTest.machine())
        self.assertFalse(any("No tests found" in n for n in det.notes), det.notes)
        empty = make_repo(self.base / "e", FIXTURES["empty"])
        self.assertIn("only safety net", D.detect_all(empty, None, self.base, StackTest.machine()).notes[0])

    def test_owner_and_profile(self):
        root = make_repo(self.base / "g", FIXTURES["go"])
        util.run(["git", "init", "-q", str(root)], check=True)
        util.run(["git", "-C", str(root), "config", "user.name", "Sam Lee"], check=True)
        self.assertEqual(D.detect_owner(root).value, "Sam")
        det = D.detect_all(root, {"project": {"owner": "Alex"}}, self.base, StackTest.machine())
        self.assertEqual((det.value("project.owner"), det.values["project.owner"].source), ("Alex", "your profile"))
        util.run(["git", "-C", str(root), "config", "user.name", "x@y.z"], check=True)
        self.assertEqual(D.detect_owner(root).value, "the owner")

    def test_timezone_env(self):
        with mock.patch.dict(os.environ, {"TZ": "Asia/Kolkata"}):
            self.assertEqual(D.detect_timezone().value, "Asia/Kolkata")
        with mock.patch.dict(os.environ, {"TZ": "Not/AZone"}):
            self.assertTrue(D.valid_timezone(D.detect_timezone().value))


class VerifyGateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "r"
        util.run(["git", "init", "-q", "-b", "main", str(self.root)], check=True)
        (self.root / "ok.txt").write_text("1")
        util.run(["git", "-C", str(self.root), "add", "."], check=True)
        util.run(["git", "-C", str(self.root), "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "x"],
                 check=True)
        self.env = mock.patch.dict(os.environ, {"AGENTRYKIT_STATE_DIR": str(Path(self.tmp.name) / "state")})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_pass_fail_timeout_and_cleanup(self):
        st, secs, log = D.verify_gate(self.root, "touch setup-ran", "test -f ok.txt && test -f setup-ran", 1)
        self.assertEqual(st, "pass")
        self.assertIn("setup-ran", Path(log).read_text())
        self.assertEqual(D.verify_gate(self.root, "", "exit 3", 1)[0], "fail")
        self.assertEqual(D.verify_gate(self.root, "", "sleep 30", 0.02)[0], "timeout")
        wts = util.run(["git", "-C", str(self.root), "worktree", "list"]).stdout.strip().splitlines()
        self.assertEqual(len(wts), 1, wts)
        self.assertFalse((self.root / "setup-ran").exists())


if __name__ == "__main__":
    unittest.main()
