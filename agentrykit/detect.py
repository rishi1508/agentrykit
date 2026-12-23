"""Detection for `ak init` and `ak detect`.

Pure functions over a directory: no network, and no command is run except git queries, tool
version checks and `verify_gate`. Every value comes back as a `Found` with where it came from and
how sure we are, so init can print its sources and ask only about what is unclear.
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shlex
import signal
import subprocess
import sys
import time
import tomllib
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from . import util

STACK_ORDER = ("node", "python", "go", "rust", "java")
LEVEL = {"low": 0, "medium": 1, "high": 2}


@dataclass
class Found:
    value: Any
    source: str
    confidence: str = "high"      # high | medium | low


@dataclass
class Detection:
    values: dict[str, Found] = field(default_factory=dict)
    questions: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def value(self, key: str, default: Any = None) -> Any:
        f = self.values.get(key)
        return f.value if f else default


# ---------- small readers ----------

def _text(p: Path) -> str:
    try:
        return p.read_text(errors="replace")
    except OSError:
        return ""


def _json(p: Path) -> dict:
    try:
        d = json.loads(p.read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _toml(p: Path) -> dict:
    try:
        return tomllib.loads(p.read_text())
    except (OSError, tomllib.TOMLDecodeError):
        return {}


def make_targets(root: Path) -> set[str]:
    return set(re.findall(r"^([A-Za-z0-9_.-]+)\s*:(?!=)", _text(root / "Makefile"), re.M))


def _node_pm(root: Path) -> str:
    if (root / "pnpm-lock.yaml").exists():
        return "pnpm"
    if (root / "yarn.lock").exists():
        return "yarn"
    if (root / "bun.lockb").exists() or (root / "bun.lock").exists():
        return "bun"
    return "npm"


def _node_pkg(root: Path) -> tuple[dict, dict]:
    pkg = _json(root / "package.json")
    deps = {**(pkg.get("dependencies") or {}), **(pkg.get("devDependencies") or {})}
    return (pkg.get("scripts") or {}), deps


def _py_blob(root: Path) -> str:
    names = ("pyproject.toml", "setup.py", "setup.cfg", "tox.ini", "requirements.txt", "requirements-dev.txt",
             "requirements_dev.txt", "dev-requirements.txt")
    return "\n".join(_text(root / n) for n in names)


def _py_run(root: Path) -> str:
    if (root / "uv.lock").exists():
        return "uv run "
    if (root / "poetry.lock").exists():
        return "poetry run "
    return ""


def find_venv(root: Path) -> Path | None:
    """The project's own virtualenv (.venv or venv with a python in it), as an absolute path."""
    for name in (".venv", "venv"):
        d = Path(root).resolve() / name
        if (d / "bin" / "python").exists():
            return d
    return None


_PY_HEAD = re.compile(r"(^|&&|\|\||;|\()(\s*)(pytest|python3?|ruff|mypy|flake8)(?=\s|$|\))")
_REL_VENV = re.compile(r"(^|[\s;&|(])(?:\./)?(\.venv|venv)/bin/")


def use_venv(cmd: str, venv: Path) -> str:
    """Point a command's python tools at the venv by absolute path, so a fresh worktree finds them too."""
    if not cmd:
        return cmd
    py = shlex.quote(str(venv / "bin" / "python"))
    cmd = _REL_VENV.sub(lambda m: m.group(1) + shlex.quote(str(Path(venv).parent / m.group(2) / "bin")) + "/", cmd)

    def sub(m: re.Match) -> str:
        tool = m.group(3)
        if tool == "pytest":
            new = f"{py} -m pytest"
        elif tool in ("python", "python3"):
            new = py
        elif (venv / "bin" / tool).exists():
            new = shlex.quote(str(venv / "bin" / tool))
        else:
            return m.group(0)
        return m.group(1) + m.group(2) + new
    return _PY_HEAD.sub(sub, cmd)


# ---------- stack and commands ----------

def _stack_evidence(root: Path) -> dict[str, list[str]]:
    ev: dict[str, list[str]] = {}
    if (root / "package.json").is_file():
        ev["node"] = ["package.json"]
    py = [n for n in ("pyproject.toml", "setup.py", "setup.cfg") if (root / n).is_file()]
    py += sorted(p.name for p in root.glob("requirements*.txt"))
    if py:
        ev["python"] = py
    if (root / "go.mod").is_file():
        ev["go"] = ["go.mod"]
    if (root / "Cargo.toml").is_file():
        ev["rust"] = ["Cargo.toml"]
    java = [n for n in ("pom.xml", "build.gradle", "build.gradle.kts") if (root / n).is_file()]
    if java:
        ev["java"] = java
    return ev


def detect_stack(root: Path) -> tuple[str, list[str]]:
    """(stack, evidence files). Several manifests at the root: node, python, go, rust, java wins."""
    ev = _stack_evidence(Path(root))
    for s in STACK_ORDER:
        if s in ev:
            return s, ev[s]
    return "other", []


def _cmds_node(root: Path) -> dict[str, Found]:
    scripts, deps = _node_pkg(root)
    pm = _node_pm(root)
    src = "package.json scripts"
    out: dict[str, Found] = {}

    def run(name: str) -> str:
        return f"{pm} test" if name == "test" else f"{pm} run {name}"
    test = scripts.get("test", "")
    if test and "no test specified" not in test:
        out["commands.test"] = Found(run("test"), f"{src}.test")
    if "lint" in scripts:
        out["commands.lint"] = Found(run("lint"), f"{src}.lint")
    if "build" in scripts:
        out["commands.build"] = Found(run("build"), f"{src}.build")
    for name in ("typecheck", "type-check", "tsc", "check-types"):
        if name in scripts:
            out["typecheck"] = Found(run(name), f"{src}.{name}")
            break
    if "vitest" in deps:
        out["commands.targeted_test"] = Found("npx vitest run {files}", "package.json devDependencies vitest")
    elif "jest" in deps:
        out["commands.targeted_test"] = Found("npx jest {files}", "package.json devDependencies jest")
    elif "commands.test" in out:
        out["commands.targeted_test"] = Found(f"{pm} test -- {{files}}", f"{src}.test", "medium")
    if pm == "npm":
        lock = (root / "package-lock.json").exists() or (root / "npm-shrinkwrap.json").exists()
        out["commands.worktree_setup"] = Found("npm ci" if lock else "npm install",
                                               "package-lock.json" if lock else "package.json (no lock file)",
                                               "high" if lock else "medium")
    else:
        setup = {"pnpm": "pnpm install --frozen-lockfile", "yarn": "yarn install --frozen-lockfile",
                 "bun": "bun install"}[pm]
        out["commands.worktree_setup"] = Found(setup, {"pnpm": "pnpm-lock.yaml", "yarn": "yarn.lock",
                                                       "bun": "bun.lock"}[pm])
    return out


def _cmds_python(root: Path) -> dict[str, Found]:
    blob = _py_blob(root)
    run = _py_run(root)
    py = "python" if run else "python3"
    out: dict[str, Found] = {}
    pytest_src = None
    if re.search(r"\bpytest\b", blob):
        pytest_src = "pytest in the project's dependencies"
    elif (root / "pytest.ini").exists():
        pytest_src = "pytest.ini"
    elif (root / "conftest.py").exists() or (root / "tests" / "conftest.py").exists():
        pytest_src = "conftest.py"
    if pytest_src:
        out["commands.test"] = Found(f"{run}pytest -q", pytest_src)
        out["commands.targeted_test"] = Found(f"{run}pytest -q {{files}}", pytest_src)
    elif (root / "tests").is_dir():
        out["commands.test"] = Found(f"{run}{py} -m unittest discover -s tests", "tests/ directory", "medium")
        out["commands.targeted_test"] = Found(f"{run}{py} -m unittest {{files}}", "tests/ directory", "medium")
    if "[tool.ruff" in blob or re.search(r"\bruff\b", blob) or (root / "ruff.toml").exists() \
            or (root / ".ruff.toml").exists():
        out["commands.lint"] = Found(f"{run}ruff check .", "ruff configured")
    elif (root / ".flake8").exists() or "[flake8]" in blob:
        out["commands.lint"] = Found(f"{run}flake8", "flake8 configured")
    if "mypy" in blob and ("[tool.mypy" in blob or (root / "mypy.ini").exists()):
        out["typecheck"] = Found(f"{run}mypy .", "mypy configured", "medium")
    if (root / "uv.lock").exists():
        out["commands.worktree_setup"] = Found("uv sync", "uv.lock")
    elif (root / "poetry.lock").exists():
        out["commands.worktree_setup"] = Found("poetry install", "poetry.lock")
    else:
        out["commands.worktree_setup"] = Found("", "no lock file", "low")
    return out


def _cmds_go(root: Path) -> dict[str, Found]:
    lint = "go vet ./..."
    if any(root.glob(".golangci.*")):
        lint += " && golangci-lint run"
    return {"commands.test": Found("go test ./...", "go.mod"),
            "commands.lint": Found(lint, "go.mod"),
            "commands.build": Found("go build ./...", "go.mod"),
            "commands.targeted_test": Found("go test {files}", "go.mod"),
            "commands.worktree_setup": Found("go mod download", "go.mod")}


def _cmds_rust(root: Path) -> dict[str, Found]:
    return {"commands.test": Found("cargo test", "Cargo.toml"),
            "commands.lint": Found("cargo clippy -- -D warnings", "Cargo.toml"),
            "commands.build": Found("cargo build", "Cargo.toml"),
            "commands.targeted_test": Found("cargo test {files}", "Cargo.toml"),
            "commands.worktree_setup": Found("cargo fetch", "Cargo.toml")}


def _cmds_java(root: Path) -> dict[str, Found]:
    if (root / "pom.xml").is_file():
        src = "pom.xml"
        test, build = "mvn -q test", "mvn -q -DskipTests package"
    else:
        src = "build.gradle.kts" if (root / "build.gradle.kts").is_file() else "build.gradle"
        gr = "./gradlew" if (root / "gradlew").exists() else "gradle"
        test, build = f"{gr} test", f"{gr} assemble"
    return {"commands.test": Found(test, src), "commands.build": Found(build, src),
            "commands.targeted_test": Found(test, src, "medium"),
            "commands.worktree_setup": Found("", src, "low")}


_STACK_CMDS = {"node": _cmds_node, "python": _cmds_python, "go": _cmds_go, "rust": _cmds_rust, "java": _cmds_java}


def detect_commands(root: Path, stack: str) -> dict[str, Found]:
    """Commands from the manifest. Keys are config keys, plus 'typecheck' and 'commands.gate'."""
    root = Path(root)
    out = _STACK_CMDS[stack](root) if stack in _STACK_CMDS else {}
    targets = make_targets(root)
    for t in ("test", "lint", "build"):
        if t in targets and f"commands.{t}" not in out:
            out[f"commands.{t}"] = Found(f"make {t}", f"Makefile target {t}")
    parts = [out[k].value for k in ("typecheck", "commands.lint", "commands.test") if k in out and out[k].value]
    gate = Found(" && ".join(parts), "manifest: " + ", ".join(
        k.split(".")[-1] for k in ("typecheck", "commands.lint", "commands.test") if k in out and out[k].value),
        "high" if "commands.test" in out else "medium")
    for t in ("check", "ci"):
        if t in targets:
            gate = Found(f"make {t}", f"Makefile target {t}")
            break
    if gate.value:
        out["commands.gate"] = gate
    return out


# ---------- CI ----------

NOT_A_CHECK = re.compile(
    r"^(cd|echo|export|mkdir|cp|set|source|\.)\s|install|(^|\s)ci$|checkout|cache|login|deploy|publish|release"
    r"|upload|docker push|\baws |\bgcloud |\bkubectl |\bterraform |secrets\.|\$\{\{|\bcurl |\bssh ")
IS_A_CHECK = re.compile(r"test|lint|check|vet|clippy|tsc|typecheck|mypy|ruff|eslint|build|verify|fmt --check"
                        r"|format:check")
CI_FILES = (".gitlab-ci.yml", ".circleci/config.yml", "azure-pipelines.yml", "bitbucket-pipelines.yml")
KEY_LINE = re.compile(r"^(\s*)(?:-\s+)?(run|script|bash|command)\s*:\s*(.*)$")


def _strip_quotes(s: str) -> str:
    s = s.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "'\"":
        return s[1:-1]
    return s


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _gh_triggers_on_change(text: str) -> bool:
    """A GitHub workflow counts if its `on:` block mentions pull_request or push."""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        m = re.match(r"""^(on|"on"|'on'|true)\s*:\s*(.*)$""", line)
        if not m:
            continue
        block = [m.group(2)]
        for nxt in lines[i + 1:]:
            if nxt.strip() and not nxt.startswith((" ", "\t", "#")):
                break
            block.append(nxt)
        body = "\n".join(block)
        return bool(re.search(r"\bpull_request\b|\bpush\b", body))
    return False


def ci_commands(text: str) -> list[str]:
    """Every command a CI file runs (its `run` steps), before the check/not-a-check filters."""
    lines = text.splitlines()
    cmds: list[str] = []
    i = 0
    while i < len(lines):
        m = KEY_LINE.match(lines[i])
        if not m:
            i += 1
            continue
        ind, key, val = len(m.group(1)), m.group(2), m.group(3).split(" #")[0].strip()
        i += 1
        if val[:1] in ("|", ">"):
            block = []
            while i < len(lines) and (not lines[i].strip() or _indent(lines[i]) > ind):
                block.append(lines[i].strip())
                i += 1
            cmds += [b for b in block if b and not b.startswith("#")]
        elif val.startswith("["):
            cmds += [_strip_quotes(x) for x in val.strip("[]").split(",") if x.strip()]
        elif val:
            cmds.append(_strip_quotes(val))
        elif key == "script":
            while i < len(lines) and (not lines[i].strip() or _indent(lines[i]) >= ind):
                s = lines[i].strip()
                if s and not s.startswith("- ") and not s.startswith("#"):
                    break
                if s.startswith("- "):
                    cmds.append(_strip_quotes(s[2:]))
                i += 1
    out = []
    for c in cmds:
        for part in c.split(" && "):
            part = part.strip()
            if part:
                out.append(part)
    return out


def is_check(cmd: str) -> bool:
    return bool(IS_A_CHECK.search(cmd)) and not NOT_A_CHECK.search(cmd)


def resolves(cmd: str, root: Path, stack: str | None = None) -> bool:
    """True when the command can run here: its script, Make target or tool belongs to this repo."""
    root = Path(root)
    w = cmd.split()
    if not w:
        return False
    tool = w[0]
    scripts, deps = _node_pkg(root) if (root / "package.json").is_file() else ({}, {})
    if tool in ("npm", "pnpm", "yarn", "bun") and len(w) > 1:
        name = w[2] if w[1] in ("run", "run-script") and len(w) > 2 else w[1]
        return name in scripts
    if tool == "npx" and len(w) > 1:
        return w[1] in deps or (w[1] == "tsc" and "typescript" in deps)
    if tool == "make" and len(w) > 1:
        return w[1] in make_targets(root)
    if tool == "go":
        return (root / "go.mod").is_file()
    if tool == "cargo":
        return (root / "Cargo.toml").is_file()
    if tool in ("mvn", "./mvnw"):
        return (root / "pom.xml").is_file()
    if tool in ("gradle", "./gradlew"):
        return any((root / g).is_file() for g in ("build.gradle", "build.gradle.kts"))
    py_tools = ("pytest", "ruff", "flake8", "mypy", "python", "python3", "uv", "poetry", "tox")
    if tool in py_tools:
        return (stack or detect_stack(root)[0]) == "python" or bool(_stack_evidence(root).get("python"))
    return False


def parse_ci(root: Path) -> list[Found]:
    root = Path(root)
    files = sorted((root / ".github" / "workflows").glob("*.y*ml"))
    files += [root / f for f in CI_FILES if (root / f).is_file()]
    stack = detect_stack(root)[0]
    out: list[Found] = []
    for f in files:
        text = _text(f)
        if f.parent.name == "workflows" and not _gh_triggers_on_change(text):
            continue
        rel = str(f.relative_to(root))
        for cmd in ci_commands(text):
            if is_check(cmd):
                out.append(Found(cmd, rel, "high" if resolves(cmd, root, stack) else "medium"))
    return out


# ---------- docs ----------

DOC_FILES = ("CLAUDE.md", "AGENTS.md", "CONTRIBUTING.md", "README.md")


def parse_docs(root: Path) -> list[Found]:
    root = Path(root)
    stack = detect_stack(root)[0]
    out: list[Found] = []
    for name in DOC_FILES:
        fence = False
        for line in _text(root / name).splitlines():
            if line.strip().startswith("```"):
                fence = not fence
                continue
            if not fence:
                continue
            cmd = re.sub(r"^\s*\$\s+", "", line).split(" # ")[0].strip()
            if cmd and is_check(cmd):
                out.append(Found(cmd, name, "medium" if resolves(cmd, root, stack) else "low"))
    return out


# ---------- choosing the gate ----------

NO_TESTS = "no tests found: "

def _dedupe(xs: list[str]) -> list[str]:
    seen, out = set(), []
    for x in xs:
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out


def choose_gate(manifest: dict[str, Found], ci: list[Found], docs: list[Found], smoke: str = "") -> Found:
    high = [f for f in ci if f.confidence == "high"]
    if high:
        return Found(" && ".join(_dedupe([f.value for f in high])),
                     ", ".join(_dedupe([f.source for f in high])), "high")
    test = manifest.get("commands.test")
    gate = manifest.get("commands.gate")
    if gate and gate.value and (test or gate.value.startswith("make ")):
        probe = test.value if test else gate.value
        seen = any(probe in f.value for f in ci + docs)
        return Found(gate.value, gate.source, "high" if seen else "medium")
    good_docs = [f for f in docs if f.confidence == "medium"]
    if good_docs:
        return Found(" && ".join(_dedupe([f.value for f in good_docs])),
                     ", ".join(_dedupe([f.source for f in good_docs])), "low")
    # no tests anywhere: a minimal gate, so a broken build or lint still cannot land
    parts = [manifest[k].value for k in ("typecheck", "commands.lint", "commands.build")
             if k in manifest and manifest[k].value]
    if parts:
        return Found(" && ".join(_dedupe(parts)), NO_TESTS + "build + lint", "low")
    if gate and gate.value:
        return Found(gate.value, gate.source, "low")
    if smoke:
        return Found(smoke, NO_TESTS + "smoke command", "low")
    return Found("", "nothing found", "low")


def smoke_command(root: Path, stack: str) -> str:
    """A cheap check that fails when the code cannot even load, for repos with nothing else to run."""
    if stack == "python":
        return "python3 -m compileall -q -x '/(\\.|node_modules|venv)' ."
    if stack == "node":
        main = str(_json(Path(root) / "package.json").get("main") or "")
        if main.endswith((".js", ".cjs", ".mjs")) and (Path(root) / main).is_file():
            return f"node --check {main}"
    return ""


def no_tests_note(gate: Found) -> str | None:
    """Plain words for `ak init` when the repo has no tests; None when it has some."""
    if gate.value and not gate.source.startswith(NO_TESTS):
        return None
    if not gate.value:
        return ("No tests found, and nothing to build or lint. Give the gate a smoke command, one that fails "
                "when the app is broken. The gate is your only safety net: nothing reaches main without it.")
    what = "loads" if "smoke" in gate.source else "builds and lints"
    return (f"No tests found, so the gate only checks that the code {what}. It is your safety net: nothing "
            "reaches main unless it passes. Add tests to it when you can.")


# ---------- safety + verifying the gate ----------

UNSAFE = [(re.compile(p), why) for p, why in (
    (r"\bdeploy", "deploys"), (r"\bpublish", "publishes"), (r"\bpush\b", "pushes"),
    (r"\brelease", "releases"), (r"\brm\s+-[a-zA-Z]*r[a-zA-Z]*f|\brm\s+-[a-zA-Z]*f[a-zA-Z]*r", "rm -rf"),
    (r"\bsudo\b", "sudo"), (r"\bterraform\b", "terraform"), (r"\bkubectl\b", "kubectl"),
    (r"\bprod(uction)?\b", "mentions prod"), (r"\|\s*(sh|bash)\b", "pipes into a shell"),
)]


def is_unsafe(cmd: str) -> str | None:
    for rx, why in UNSAFE:
        if rx.search(cmd or ""):
            return why
    return None


def verify_gate(root: Path, setup_cmd: str, gate_cmd: str, timeout_min: float,
                log: Path | None = None) -> tuple[str, float, str]:
    """Run setup + gate once on HEAD in a throw-away worktree. -> (status, seconds, log path).

    status: 'pass', 'fail' or 'timeout'. The worktree is always removed.
    """
    root = Path(root)
    sd = util.state_dir(root)
    wt = sd / "wt" / "_verify"
    log = log or sd / "logs" / "init-gate.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    util.run(["git", "-C", str(root), "worktree", "remove", "--force", str(wt)])
    util.run(["git", "-C", str(root), "worktree", "prune"])
    r = util.run(["git", "-C", str(root), "worktree", "add", "--detach", str(wt), "HEAD"])
    if r.returncode != 0:
        log.write_text(r.stdout + r.stderr)
        return "fail", 0.0, str(log)
    script = " && ".join(f"( {c} )" for c in (setup_cmd, gate_cmd) if c)
    start = time.monotonic()
    status = "fail"
    try:
        with open(log, "w") as fh:
            fh.write(f"$ {script}\n")
            fh.flush()
            p = subprocess.Popen(["bash", "-c", script], cwd=wt, stdout=fh, stderr=subprocess.STDOUT,
                                 stdin=subprocess.DEVNULL, start_new_session=True)
            try:
                status = "pass" if p.wait(timeout=timeout_min * 60) == 0 else "fail"
            except subprocess.TimeoutExpired:
                status = "timeout"
                for sig in (signal.SIGTERM, signal.SIGKILL):
                    try:
                        os.killpg(p.pid, sig)
                    except ProcessLookupError:
                        break
                    try:
                        p.wait(timeout=5)
                        break
                    except subprocess.TimeoutExpired:
                        continue
    finally:
        util.run(["git", "-C", str(root), "worktree", "remove", "--force", str(wt)])
        util.run(["git", "-C", str(root), "worktree", "prune"])
    return status, round(time.monotonic() - start, 1), str(log)


_PIP_NAME = {"yaml": "PyYAML", "PIL": "Pillow", "cv2": "opencv-python", "sklearn": "scikit-learn",
             "bs4": "beautifulsoup4", "dateutil": "python-dateutil", "dotenv": "python-dotenv"}
_NO_MODULE = re.compile(r"ModuleNotFoundError: No module named '([^'.]+)")
_NO_CMD = re.compile(r"^(?:bash: (?:line \d+: )?)?(\S+): (?:command not found|No such file or directory)\s*$", re.M)
_ERRORISH = re.compile(r"\b(\w*Error|error|ERROR|FAILED|Traceback|fatal)\b")


def gate_failure_cause(log_text: str, root: Path | None = None, gate: str = "") -> tuple[str, str]:
    """(the most likely cause, a command that fixes it) from a failed gate's output; '' when unknown."""
    mods = _NO_MODULE.findall(log_text)
    if mods:
        mod = max(set(mods), key=mods.count)
        n = mods.count(mod)
        cause = f"ModuleNotFoundError: No module named '{mod}'" + (f" ({n} times)" if n > 1 else "")
        venv = find_venv(root) if root else None
        if venv and str(venv) not in gate:
            fixed = use_venv(gate, venv)
            if fixed != gate:
                return cause, f"the gate runs outside {venv.name}/, which has it: ak config set commands.gate {shlex.quote(fixed)}"
        py = shlex.quote(str(venv / "bin" / "python")) if venv else "python3"
        return cause, f"{py} -m pip install {_PIP_NAME.get(mod, mod)}  (or add it to the project's dependencies)"
    m = _NO_CMD.search(log_text)
    if m:
        what = m.group(1)
        if "/" in what and not what.startswith("/"):
            return m.group(0).strip(), (f"'{what}' is relative and the gate runs in a fresh checkout of HEAD, where "
                                        "untracked files are missing: use an absolute path")
        return m.group(0).strip(), f"install '{what}' or put its full path in the gate"
    lines = [ln.strip() for ln in log_text.splitlines()[1:] if ln.strip()]
    errs = [ln for ln in lines if _ERRORISH.search(ln)]
    return (errs[-1] if errs else (lines[-1] if lines else "")), ""


# ---------- machine and caps ----------

def _ram_gb() -> float:
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemTotal:"):
                return round(int(line.split()[1]) / 1024 / 1024, 1)
    except OSError:
        pass
    r = util.run(["sysctl", "-n", "hw.memsize"])
    if r.returncode == 0 and r.stdout.strip().isdigit():
        return round(int(r.stdout.strip()) / 1024 ** 3, 1)
    return 0.0


def _version(cmd: list[str]) -> str | None:
    r = util.run(cmd, timeout=10)
    return (r.stdout or r.stderr).strip().splitlines()[0] if r.returncode == 0 and (r.stdout or r.stderr).strip() else None


def detect_machine() -> dict[str, Found]:
    sysname = platform.system().lower()
    osname = {"darwin": "macos"}.get(sysname, sysname)
    ram = _ram_gb()
    claude = util.which("claude")
    return {
        "system.os": Found(osname, "platform.system()"),
        "system.cores": Found(os.cpu_count() or 1, "os.cpu_count()"),
        "system.ram_gb": Found(ram, "/proc/meminfo" if Path("/proc/meminfo").exists() else "sysctl hw.memsize",
                               "high" if ram else "low"),
        "tools.python": Found(platform.python_version(), sys.executable),
        "tools.git": Found(_version(["git", "--version"]), "git --version"),
        "tools.tmux": Found(_version(["tmux", "-V"]), "tmux -V"),
        "tools.claude": Found(_version(["claude", "--version"]) if claude else None, claude or "not on PATH"),
    }


MAX_CHATS = 16      # the default chat ceiling (limits.max_chats, home.max_chats); never cut to the laptop


def _clamp(v: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, v))


def suggest_limits(cores: int, ram_gb: float, gate_seconds: float | None = None) -> dict[str, Any]:
    """Caps from the machine and the gate time. Unknown RAM (0) leaves cores to decide.
    max_chats is not cut to the machine: it is a ceiling, MAX_CHATS; usage pacing and the machine-safety
    limits returned here (mem_floor_gb, heavy_slots) decide how many chats really run."""
    by_ram = int((ram_gb - 4) // 3) if ram_gb else cores // 2
    machine = _clamp(min(cores // 2, by_ram), 1, 8)
    dev = _clamp(machine - 2, 1, 4)
    if gate_seconds:
        dev = min(dev, max(1, int(3600 / max(gate_seconds, 60) / 2)))
    return {
        "max_chats": MAX_CHATS,
        "developer": dev,
        "reviewer": 1,
        "heavy_slots": 1 if cores < 12 else 2,
        "mem_floor_gb": 4.0 if ram_gb >= 16 else round(max(1.5, ram_gb / 4), 1),
    }


# ---------- the rest ----------

def project_name(root: Path) -> Found:
    """The folder name; a manifest's name is only a hint (package_name)."""
    return Found(Path(root).name, "folder name")


def package_name(root: Path) -> Found | None:
    """The name a manifest gives the project, if any."""
    root = Path(root)
    name = _json(root / "package.json").get("name")
    if name:
        return Found(str(name).split("/")[-1].lstrip("@") or root.name, "package.json name")
    for f, sec in (("pyproject.toml", "project"), ("Cargo.toml", "package")):
        name = _toml(root / f).get(sec, {}).get("name")
        if name:
            return Found(str(name), f"{f} {sec}.name")
    m = re.search(r"^module\s+(\S+)", _text(root / "go.mod"), re.M)
    if m:
        return Found(m.group(1).rstrip("/").rsplit("/", 1)[-1], "go.mod module")
    return None


def detect_branch(root: Path) -> Found:
    root = Path(root)
    r = util.run(["git", "-C", str(root), "symbolic-ref", "--short", "refs/remotes/origin/HEAD"])
    if r.returncode == 0 and r.stdout.strip():
        return Found(r.stdout.strip().split("/", 1)[-1], "origin/HEAD")
    for b in ("main", "master"):
        if util.run(["git", "-C", str(root), "rev-parse", "--verify", "-q", f"refs/heads/{b}"]).returncode == 0:
            return Found(b, f"branch {b} exists")
    r = util.run(["git", "-C", str(root), "branch", "--show-current"])
    return Found(r.stdout.strip() or "main", "current branch", "medium")


def detect_owner(root: Path) -> Found:
    r = util.run(["git", "-C", str(root), "config", "user.name"])
    name = r.stdout.strip().split()[0] if r.returncode == 0 and r.stdout.strip() else ""
    if name and "@" not in name:
        return Found(name, "git config user.name (first word)")
    return Found("the owner", "default", "medium")


def detect_timezone() -> Found:
    tz = os.environ.get("TZ", "").lstrip(":")
    if tz and valid_timezone(tz):
        return Found(tz, "$TZ")
    if util.which("timedatectl"):
        r = util.run(["timedatectl", "show", "-p", "Timezone", "--value"], timeout=5)
        if r.returncode == 0 and valid_timezone(r.stdout.strip()):
            return Found(r.stdout.strip(), "timedatectl")
    try:
        link = os.readlink("/etc/localtime")
        if "zoneinfo/" in link and valid_timezone(link.split("zoneinfo/", 1)[1]):
            return Found(link.split("zoneinfo/", 1)[1], "/etc/localtime")
    except OSError:
        pass
    return Found("UTC", "default", "medium")


def valid_timezone(tz: str) -> bool:
    if not tz:
        return False
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo(tz)
        return True
    except Exception:   # noqa: BLE001 - any failure means "not a zone"
        return False


# ---------- all of it ----------

def detect_all(root: Path, profile: dict | None = None, home: Path | None = None,
               machine: dict[str, Found] | None = None) -> Detection:
    root = Path(root)
    det = Detection()
    v = det.values
    stack, evidence = detect_stack(root)
    v["project.stack"] = Found(stack, ", ".join(evidence) or "no manifest", "high" if evidence else "low")
    others = [s for s in STACK_ORDER if s in _stack_evidence(root) and s != stack]
    if others:
        det.notes.append(f"Also found {', '.join(others)} files; commands come from {stack}.")
    v["project.name"] = project_name(root)
    pkg = package_name(root)
    if pkg and pkg.value != v["project.name"].value:
        det.notes.append(f"{pkg.source} is '{pkg.value}'; the project is named after its folder "
                         f"(`ak init --name {pkg.value}` to use that instead).")
    v["project.main_branch"] = detect_branch(root)
    owner = ((profile or {}).get("project") or {}).get("owner")
    v["project.owner"] = Found(owner, "your profile") if owner else detect_owner(root)
    manifest = detect_commands(root, stack)
    for k, f in manifest.items():
        if k.startswith("commands.") and k != "commands.gate":
            v[k] = f
    ci, docs = parse_ci(root), parse_docs(root)
    gate = choose_gate(manifest, ci, docs, smoke_command(root, stack))
    v["commands.gate"] = gate
    note = no_tests_note(gate)
    if note:
        det.notes.insert(0, note)
    if gate.confidence == "low":
        det.questions.append("commands.gate")
    venv = find_venv(root) if stack == "python" and not _py_run(root) else None
    if venv:
        for k in [k for k in v if k.startswith("commands.")]:
            f = v.get(k)
            if f and f.value and use_venv(f.value, venv) != f.value:
                v[k] = Found(use_venv(f.value, venv), f"{f.source} + {venv.name}/", f.confidence)
        det.notes.append(f"Python commands use the project's virtualenv {venv}/bin/python "
                         "(absolute, so worktrees and the gate find it).")
    elif stack == "python" and not v.get("commands.worktree_setup", Found("", "")).value:
        det.notes.append("No install step found for Python (no uv.lock or poetry.lock); "
                         "set commands.worktree_setup if worktrees need one.")
    v["schedule.timezone"] = detect_timezone()
    m = machine if machine is not None else detect_machine()
    v.update({k: f for k, f in m.items() if k.startswith("system.")})
    cores = int(m["system.cores"].value or 1)
    ram = float(m["system.ram_gb"].value or 0)
    lim = suggest_limits(cores, ram)
    src = f"{cores} cores, {ram:g} GB RAM"
    v["limits.max_chats"] = Found(lim["max_chats"], src)
    v["limits.heavy_slots"] = Found(lim["heavy_slots"], src)
    v["limits.mem_floor_gb"] = Found(lim["mem_floor_gb"], src)
    v["roles.developer.cap"] = Found(lim["developer"], src)
    from . import logins
    found, notes = logins.get().detect(Path(home or Path.home()), profile or {})
    v.update(found)
    det.notes += notes
    if not profile:
        det.questions.append("project.user_type")
    for k, f in m.items():
        if k.startswith("tools."):
            v[k] = f
    return det


# ---------- CLI ----------

def cmd_detect(a) -> int:
    root = util.project_root(a.dir)
    prof = None
    try:
        from . import profile as P
        prof = P.load()
    except Exception:   # noqa: BLE001 - detection works without a profile
        prof = None
    det = detect_all(root, prof)
    if a.json:
        print(json.dumps({"values": {k: asdict(f) for k, f in det.values.items()},
                          "questions": det.questions, "notes": det.notes}, indent=2, default=str))
        return 0
    w = max(len(k) for k in det.values)
    for k, f in det.values.items():
        val = json.dumps(f.value) if not isinstance(f.value, str) else (f.value or '""')
        print(f"{k:<{w}}  {val}  [{f.confidence}: {f.source}]")
    for n in det.notes:
        print(f"note: {n}")
    if det.questions:
        print("would ask: " + ", ".join(det.questions))
    return 0


def register(sub) -> None:
    p = sub.add_parser("detect", help="show what `ak init` would detect, with sources")
    p.add_argument("--json", action="store_true")
    p.add_argument("--dir", default=None, help="project directory (default: here)")
    p.set_defaults(func=cmd_detect)


def main(argv: list[str] | None = None) -> int:   # pragma: no cover - debugging aid
    ap = argparse.ArgumentParser(prog="ak detect")
    sub = ap.add_subparsers()
    register(sub)
    a = ap.parse_args(["detect", *(argv or [])])
    return a.func(a)
