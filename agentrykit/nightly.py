"""Full test runs once a night, the changed piece's tests by day.

With `[home] full_test_hours = "2-8"` (empty = off) a project's whole test suite runs only between those hours, once a
night, and only when its main moved since the last full run:
- `ak slot run` refuses a full run by day, or a second one, with one line saying why. `--full-ok "why"` lets one
  through (a rollback, a repair of something broken live); the reason is logged (event full_run_ok).
- `ak merge` runs commands.gate_slim, also for a change on merge.full_gate_paths when merge.area_tests names that
  area's own tests, which then run too (merge.gate_tier).
- the main check (commands.main_check, else commands.gate when gate_slim is set) is the night's full run: the watcher
  starts it (maincheck.night_once).
What counts as full: the test runners started without naming files or a filter, and commands.full_tests."""
from __future__ import annotations

import datetime as _dt
import fnmatch
import json
import os
import re
import shlex
from pathlib import Path

from agentrykit._ccommon import cfg_get, file_lock, git

_WHOLE_DIRS = {"", "tests", "test", "src", "app", "__tests__"}
_FILTERS = ("-k", "-m", "-t", "--tests", "--testNamePattern", "--changed", "--lf", "--last-failed", "--grep", "-g",
            "--onlyChanged", "-o", "--project")
_VALUED = {"-c", "--config", "--root", "--rootdir", "--dir", "--output", "--outputFile", "--reporter", "--junitxml", "--ignore",
           "--deselect", "--exclude"}       # the word after them is no test
_TEST_FILE = re.compile(r"\.(?:test|spec)\.[cm]?[jt]sx?(?::\d+)?$|(?:^|/)test_\w+\.py(?:::|$)|_test\.(?:py|go)(?:::|$)")
_NPM_FULL = {"test", "t", "test:all", "test:full", "test:run"}


def hours() -> tuple[int, int] | None:
    """(first hour, end hour) of the night, or None: off."""
    try:
        from agentrykit import registry
        a, b = str(registry.home_value("full_test_hours")).split("-")
        return int(a), int(b)
    except Exception:  # noqa: BLE001 - empty or no readable registry: off
        return None


def night(now: _dt.datetime | None = None) -> str:
    """The night `now` is in, named by the day it began on, or "" by day (or when off)."""
    h = hours()
    if h is None:
        return ""
    now = now or _dt.datetime.now()
    a, b = h
    if a < b:
        return now.date().isoformat() if a <= now.hour < b else ""
    if now.hour >= a:
        return now.date().isoformat()
    return (now.date() - _dt.timedelta(days=1)).isoformat() if now.hour < b else ""


# ---------------------------------------------------------------- what is a full run

def _narrow(args: list[str]) -> bool:
    """`args` of a test runner name a filter, a file, or a folder below the test root."""
    for before, a in zip(["", *args], args):
        if before in _VALUED:
            continue
        if a.startswith("-"):
            if a.split("=", 1)[0] in _FILTERS or a.startswith("-Pandroid.testInstrumentationRunnerArguments."):
                return True
            continue
        if "::" in a or re.search(r"\.[A-Za-z]\w*$", a) or any(c in a for c in "*?["):
            return True
        if a.rstrip("/").removeprefix("./") not in _WHOLE_DIRS | {"."} and "/" in a.rstrip("/"):
            return True
    return False


def _argv_full(argv: list[str], depth: int = 0) -> bool:
    from agentrykit import guard as G
    argv = G._trusted_unwrap(argv)
    if not argv or depth > 6:
        return False
    name = re.sub(r"\.(bat|cmd|[cm]?js)$", "", os.path.basename(argv[0]))
    args = argv[1:]
    if name in G._SHELLS:
        code = next((args[i + 1] for i, a in enumerate(args[:-1]) if re.fullmatch(r"-[a-z]*c[a-z]*", a)), "")
        return bool(code) and _text_full(code, depth + 1)
    if re.fullmatch(r"python[\d.]*", name):
        return _argv_full(G._heavy_python(args), depth + 1)
    if name in ("npx", "bunx", "uvx", "node"):
        return _argv_full(G._skip_opts(args, G._RUN_VALUE), depth + 1)
    if name in ("uv", "poetry", "pipenv", "pdm", "hatch") and args[:1] == ["run"]:
        return _argv_full(G._skip_opts(args[1:], G._RUN_VALUE), depth + 1)
    if G._HEAVY_LIGHT & set(args):
        return False
    if name in ("npm", "pnpm", "yarn", "bun"):
        rest = args[1:] if args[:1] == ["run"] else args
        return rest[:1] != [] and rest[0] in _NPM_FULL and not _narrow(rest[1:])
    if name in ("gradle", "gradlew"):       # a task without a module is every module's
        return not _narrow([a for a in args if a.startswith("-")]) and any(
            re.fullmatch(r"check|build|test([A-Z]\w*)?|connected\w*|\w+Test", a) and not a.endswith("Release")
            for a in args)
    if name == "playwright":
        return args[:1] == ["test"] and not _narrow(args[1:])
    if name == "vitest":
        return args[:1] not in (["related"], ["list"], ["init"]) and not _narrow(
            args[1:] if args[:1] in (["run"], ["bench"]) else args)
    return name in ("pytest", "py.test", "jest") and not _narrow(args)


def _text_full(text: str, depth: int = 0) -> bool:
    from agentrykit import guard as G
    try:
        return any(_argv_full(argv, depth) for argv, _r, _p in G._commands(text))
    except ValueError:
        return False


def is_full(cfg: dict, cmd: list[str] | str) -> bool:
    """`cmd` runs the project's whole test suite. One it cannot read is not one."""
    text = cmd if isinstance(cmd, str) else shlex.join(cmd)
    parts = [text, *re.split(r"&&|\|\||[;|\n]", text)] if re.search(r"&&|[;|\n]", text) else [text]
    for p in cfg_get(cfg, "commands.full_tests", []) or []:     # the project's own words, unless test files are named after them
        hits = [x for x in parts if fnmatch.fnmatch(x, f"*{p}*")]
        if any(not any(_TEST_FILE.search(w.strip("'\"")) for w in x.split()) for x in hits[1:] or hits):
            return True
    return _text_full(text) if isinstance(cmd, str) else _argv_full(list(cmd))


_RUNNER = re.compile(r"(^|[\s/'\"])(pytest|py\.test|vitest|jest|playwright|gradlew?)(?=$|[\s'\"])")


def is_named_tests(cmd: list[str] | str) -> bool:
    """`cmd` starts a test runner (one that is_full said no to names its tests)."""
    return bool(_RUNNER.search(cmd if isinstance(cmd, str) else " ".join(cmd)))


# ---------------------------------------------------------------- once per project and night

def _file() -> Path:
    from agentrykit import util
    d = util.xdg_state_home() / util.APP / "_home"
    d.mkdir(parents=True, exist_ok=True)
    return d / "full-runs.json"


def _runs() -> dict:
    try:
        d = json.loads(_file().read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def branch(cfg: dict) -> str:
    """The branch full runs test: commands.main_check_branch, else main."""
    return cfg_get(cfg, "commands.main_check_branch", "") or cfg_get(cfg, "project.main_branch", "main")


def _main_sha(root: Path, cfg: dict) -> str:
    return git("rev-parse", branch(cfg), cwd=root, check=False).strip()


def _name(root: Path, cfg: dict) -> str:
    return cfg_get(cfg, "project.name", "") or Path(root).name


def record(root: Path, cfg: dict, sha: str = "", suite: str = "") -> None:
    """A full run of the project ended with a result (green or red): the main check, or one `suite` by hand."""
    f = _file()
    with file_lock(f.with_suffix(".lock")):
        d = _runs()
        d[_name(root, cfg) + (f": {suite}" if suite else "")] = {"sha": sha or _main_sha(root, cfg), "night": night(),
                               "at": _dt.datetime.now().astimezone().isoformat(timespec="seconds")}
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps(d, indent=1))
        os.replace(tmp, f)


def refusal(root: Path, cfg: dict, now: _dt.datetime | None = None, suite: str = "") -> str:
    """Why the project's full run may not start now ("" = it may), one line. A project may have several suites
    (`suite`): each runs once, and none after the main check, which stands for all of them."""
    h = hours()
    if h is None:
        return ""
    tonight, name = night(now), _name(root, cfg)
    if not tonight:
        return (f"full test runs only at night ({h[0]:02d}:00 to {h[1]:02d}:00), once per project. By day name the "
                "changed piece's test files")
    runs = _runs()
    for last in filter(None, (runs.get(name), runs.get(f"{name}: {suite}") if suite else None)):
        if last.get("night") == tonight:
            return f"this project's full run of the night was at {str(last.get('at', ''))[11:16]}"
        if last.get("sha") and last["sha"] == _main_sha(root, cfg):
            return f"nothing was merged since the last full run ({str(last.get('at', ''))[:16].replace('T', ' ')})"
    return ""
