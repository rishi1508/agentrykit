"""The machine registry: every AgentryKit project on this machine.

File: projects.toml next to profile.toml (user config, 0600, hand-editable); AGENTRYKIT_REGISTRY
overrides the path. Written only here, under a file lock, atomically. No file = no registry:
every per-project command behaves exactly as without it.

Rows are keyed by util.project_id(root), which is folder-based and ignores project.name, so a
rename never orphans a row. A row whose root lost .agentrykit/config.toml is shown as missing,
never dropped; `ak projects remove` is the only delete.
"""
from __future__ import annotations

import datetime as _dt
import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

from agentrykit import util

VERSION = 1
PRIORITIES = ("first", "high", "normal", "low")


class RegistryError(Exception):
    pass


@dataclass
class Project:
    key: str
    name: str
    root: Path
    priority: str = "normal"
    added: str = ""
    paused: bool = False       # no new worker chats; the main chat still starts for a message or its own timer
    stopped: bool = False      # `ak stop`: paused, and nothing at all starts until `ak resume`
    pause_window: str = ""     # paused only until this usage window (its reset time) is over; "" = by a person
    missing: bool = False      # root no longer holds .agentrykit/config.toml (view only)
    parent: str | None = None  # the key of the project this one sits under (one level: a parent has no parent)


def path() -> Path:
    env = os.environ.get("AGENTRYKIT_REGISTRY")
    if env:
        return Path(env)
    from agentrykit import profile as P
    return P.path().parent / "projects.toml"


def lock_path() -> Path:
    return path().with_name("projects.lock")


def exists() -> bool:
    return path().is_file()


def _read() -> dict:
    p = path()
    if not p.is_file():
        return {}
    try:
        return tomllib.loads(p.read_text())
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise RegistryError(f"{p} does not parse ({e}); fix or move it") from None


def _dump(data: dict) -> str:
    from agentrykit.config import _key, toml_value
    lines = [f"version = {VERSION}"]
    for k, v in data.items():
        if k not in ("version", "projects") and not isinstance(v, dict):
            lines.append(f"{_key(k)} = {toml_value(v)}")
    for k, v in data.items():
        if k != "projects" and isinstance(v, dict):
            lines += ["", f"[{_key(k)}]"] + [f"{_key(a)} = {toml_value(b)}" for a, b in v.items()]
    for key, row in sorted((data.get("projects") or {}).items()):
        lines += ["", f"[projects.{_key(key)}]"] + [f"{_key(a)} = {toml_value(b)}" for a, b in row.items()]
    return "\n".join(lines) + "\n"


def _write(data: dict) -> None:
    util.atomic_write(path(), _dump(data), mode=0o600)


def _main_root(root: str | os.PathLike) -> Path:
    return (util.git_common_root(root) or Path(root)).resolve()


def home() -> dict:
    """The machine-wide [home] table (assistant_name, ...); {} without a registry."""
    h = _read().get("home")
    return h if isinstance(h, dict) else {}


# The [home] table's keys: (type, default, low, high, hint).
# Readers take home_value(); only the settings screen and `ak home rename` write them.
HOME_FIELDS: dict[str, tuple] = {
    "assistant_name": ("str", "", None, None, "What the main assistant is called (\"\" = asked at the next `ak home`)"),
    "browser": ("str", "", None, None, "ardia = chats do browser work only in the Ardia browser (an add-on: "
                "docs/ADDONS.md); \"\" = whatever browser tools your Claude Code has"),
    "language": ("str", "", None, None, "The language chats write to you in, e.g. Hindi (\"\" = the one you write in)"),
    "max_chats": ("int", 16, 1, 32, "Worker chats at once on this machine, all projects together: a ceiling; usage pacing (pace_target_pct) and machine safety (memory floor, heavy/browser slots) throttle below it"),
    "pace_target_pct": ("int", 85, 80, 85, "Aim for this % of each usage window (80-85)"),
    "weekly_cap": ("int", 1, 0, 1, "1 = the weekly (7-day) window paces worker slots like the 5-hour one; 0 = the "
                   "owner accepts running the week out: only the 5-hour window paces, "
                   "and slots stop at weekly_stop_pct with a post to Home's main chat"),
    "weekly_stop_pct": ("int", 98, 90, 100, "With weekly_cap 0: no new worker once the weekly window is at this %"),
    "autocompact_k": ("int", 400, 100, 400, "Home's main chat: auto-compact limit in thousand tokens; it compacts about 32 earlier (from its next start)"),
    "web_port": ("int", 0, 0, 65535, "Port of the local web page (0 = pick a free one)"),
    "open_browser": ("int", 0, 0, 1, "Open the web page in your browser when `ak home` starts Home (1 = yes; 0 = print the link)"),
    "idle_close_min": ("int", 20, 1, 1440, "Close a project's Assistant after this many idle minutes"),
    "idle_close_47": ("int", 0, 0, 1, "1 = idle project top chats are closed in 47 mode too (47 mode alone never "
                      "closes them); Home's main chat is never closed"),
    "tick_sec": ("int", 30, 5, 3600, "How often the machine ticker runs (seconds)"),
    "digest_hour": ("int", 7, -1, 23, "Hour the machine ticker builds _home/digest.md, each project's overnight "
                    "facts (-1 = never; `ak home digest` builds it now)"),
    "max_gates": ("int", 2, 1, 16, "Merge gates at once on this machine, all projects together; a gate over it waits "
                  "(queue time, not counted in commands.gate_timeout_min). While the load is over the core count, 1; "
                  "waiters go by ticket priority, P0 first"),
    "one_heavy_run": ("int", 0, 0, 2, "2 = a second one beside it, from another project and with 8 GB of memory free; 1 = one heavy test run at a time on this machine, all projects together: gates, "
                      "`ak slot run` heavy and browser jobs and main checks that run here; P0 first, then a main check that waited 2 h, then the nearest deadline "
                      "(ak slot deadline), then ticket priority (max_gates then counts for nothing)"),
    "full_test_hours": ("str", "", None, None, "Whole test suites run only between these hours, e.g. 2-8: once a night "
                        "per project, when something was merged; merges run the changed piece's tests (\"\" = off)"),
    "day_run_max_min": ("int", 0, 0, 240, "By day (day_run_hours) `ak slot run` does not start a run that took more than so many "
                        "minutes the last time, or states more and never ran: it goes on the night list (ak slot night) by "
                        "itself (0 = off; ak slot day on|off)"),
    "day_run_hours": ("str", "8-22", None, None, "The day of day_run_max_min, whole hours, e.g. 8-22"),
    "same_commit_once": ("int", 0, 0, 1, "1 = a test command that was green on the same commit with nothing unsaved is not "
                         "run again by `ak slot run`: it shows the old result (--again runs it)"),
    "slot_wait_max_min": ("int", 0, 0, 1440, "A run of `ak slot run` that waited so many minutes for the machine gives its "
                          "place up and says so; merge gates and the night list keep waiting (0 = off)"),
    "short_lane_min": ("int", 0, 0, 10, "With one_heavy_run: a test run that takes at most this many minutes may run "
                       "beside the heavy one, one at a time on the machine, while memory is free (0 = off)"),
    "one_run_in_use_min": ("int", 0, 0, 240, "With one_heavy_run: while somebody used this computer's keyboard or mouse in "
                           "the last so many minutes, one test run at a time in all, short ones included (GNOME; where it "
                           "cannot be read, always; 0 = off)"),
    "stall_alarm_min": ("int", 15, 0, 1440, "ask the owner on Slack (add-on) to look at Home's main chat when a message "
                        "has waited this many minutes for it (a dialog or draft there blocks typing; 0 = never)"),
    "stall_realert_min": ("int", 120, 0, 1440, "while a chat's queue or open question stays stuck, tell Home again this "
                          "often; the owner, about Home itself, one time more (0 = once)"),
}


def home_value(key: str):
    """One [home] value, or its default."""
    return home().get(key, HOME_FIELDS[key][1])


def _home_parse(key: str, text: str):
    if key not in HOME_FIELDS:
        raise RegistryError(f"unknown home key '{key}' (one of {', '.join(HOME_FIELDS)})")
    typ, _, lo, hi, _ = HOME_FIELDS[key]
    text = str(text).strip()
    if typ == "str":
        if any(c in text for c in "\n\r\"\\") or len(text) > 40:
            raise RegistryError(f"{key}: one short line, no quotes or backslashes (at most 40 characters)")
        if key == "full_test_hours" and text:
            m = re.fullmatch(r"(\d{1,2})-(\d{1,2})", text)
            if not m or int(m[1]) > 23 or int(m[2]) > 23 or int(m[1]) == int(m[2]):
                raise RegistryError("full_test_hours: two different hours from 0 to 23 like 2-8, or empty")
        if key == "browser" and text not in ("", "ardia"):
            raise RegistryError("browser: ardia, or empty")
        return text
    try:
        v = int(text)
    except ValueError:
        raise RegistryError(f"{key} must be a whole number") from None
    if not lo <= v <= hi:
        raise RegistryError(f"{key} must be between {lo} and {hi}")
    return v


def set_home(key: str, text: str):
    """Validate and write one [home] value; returns the stored value."""
    v = _home_parse(key, text)
    with util.file_lock(lock_path()):
        data = _read()
        data.setdefault("home", {})[key] = v
        _write(data)
    return v


def unset_home(key: str) -> bool:
    """Put a [home] value back to its default; False when it already was."""
    if key not in HOME_FIELDS:
        raise RegistryError(f"unknown home key '{key}'")
    if not exists():
        return False
    with util.file_lock(lock_path()):
        data = _read()
        if key not in (data.get("home") or {}):
            return False
        del data["home"][key]
        _write(data)
        return True


def _row(key: str, row: dict) -> Project:
    root = Path(row.get("root", ""))
    return Project(key=key, name=str(row.get("name") or root.name or key), root=root,
                   priority=str(row.get("priority") or "normal"), added=str(row.get("added", "")),
                   paused=bool(row.get("paused", False)),
                   stopped=bool(row.get("paused", False) and row.get("stopped", False)),
                   pause_window=str(row.get("pause_window") or "") if row.get("paused") else "",
                   parent=str(row["parent"]) if row.get("parent") else None,
                   missing=not (root / util.KIT_DIR / util.CONFIG_NAME).is_file())


def load() -> list[Project]:
    """Every registered project, missing ones included (marked), sorted by name."""
    rows = _read().get("projects") or {}
    return sorted((_row(k, r) for k, r in rows.items()), key=lambda p: (p.name.lower(), p.key))


def _config_name(root: Path) -> str:
    try:
        name = tomllib.loads(util.config_path(root).read_text()).get("project", {}).get("name")
    except (OSError, tomllib.TOMLDecodeError):
        name = None
    return str(name) if name else root.name


def _check_parent(rows: dict, key: str, parent: str) -> None:
    """May `key` sit under the registered project `parent`? One level only: never itself, never under a
    child, and never while it has children of its own (so no cycle can form either)."""
    if parent == key:
        raise RegistryError("a project cannot be its own parent")
    if parent not in rows:
        raise RegistryError(f"no registered project has the key '{parent}' (`ak projects list --json`)")
    if rows[parent].get("parent"):
        raise RegistryError(f"{rows[parent].get('name', parent)} is itself a child project; "
                            "a parent must be a top-level project (one level only)")
    kids = [str(r.get("name", k)) for k, r in rows.items() if r.get("parent") == key]
    if kids:
        raise RegistryError(f"{rows.get(key, {}).get('name', key)} has child projects ({', '.join(sorted(kids))}); "
                            "a child project cannot have children (one level only)")


def _parent_key(text: str) -> str:
    """The key of the project `text` names (key, name or path), for --parent."""
    return resolve(text).key


def ensure(root: str | os.PathLike, priority: str = "normal",
           parent: str | None = None) -> tuple[Project, bool]:
    """Register an initialised project; a no-op (False) when it is already registered. `parent` (a key,
    name or path of a registered top-level project) files the new row under it."""
    root = _main_root(root)
    if not util.config_path(root).is_file():
        raise RegistryError(f"{root} has no {util.KIT_DIR}/{util.CONFIG_NAME}; run `ak init` there first")
    if priority not in PRIORITIES:
        raise RegistryError(f"priority must be one of {', '.join(PRIORITIES)}")
    key = util.project_id(root)
    with util.file_lock(lock_path()):
        data = _read()
        rows = data.setdefault("projects", {})
        if key in rows:
            return _row(key, rows[key]), False
        pkey = _parent_key(parent) if parent else None
        if pkey:
            _check_parent(rows, key, pkey)
        rows[key] = {"name": _config_name(root), "root": str(root), "priority": priority,
                     "added": _dt.datetime.now().strftime("%Y-%m-%dT%H:%M"), "paused": False}
        if pkey:
            rows[key]["parent"] = pkey
        _write(data)
        return _row(key, rows[key]), True


def resolve(text: str) -> Project:
    """A key, a name (case-insensitive) or a path; ambiguous or unknown = RegistryError."""
    projects = load()
    hits = [p for p in projects if p.key == text]
    if not hits:
        hits = [p for p in projects if p.name.lower() == text.lower()]
    if not hits and (os.sep in text or text.startswith(".") or Path(text).exists()):
        want = _main_root(Path(text).expanduser())
        hits = [p for p in projects if p.root == want]
    if len(hits) == 1:
        return hits[0]
    if not hits:
        raise RegistryError(f"no registered project matches '{text}' (`ak projects list`)")
    raise RegistryError(f"'{text}' matches more than one project: "
                        + ", ".join(f"{p.name} ({p.key}, {p.root})" for p in hits) + "; use the key")


def _update(text: str, **fields) -> Project:
    with util.file_lock(lock_path()):
        p = resolve(text)
        data = _read()
        data["projects"][p.key].update(fields)
        _write(data)
        return _row(p.key, data["projects"][p.key])


def set_priority(text: str, priority: str) -> Project:
    if priority not in PRIORITIES:
        raise RegistryError(f"priority must be one of {', '.join(PRIORITIES)}")
    return _update(text, priority=priority)


def set_paused(text: str, paused: bool, *, stopped: bool = False) -> Project:
    return _update(text, paused=paused, stopped=paused and stopped, pause_window="")


def pause_for_window(text: str, resets_at: str) -> Project:
    """Pause until this usage window is over (the machine ticker lifts it). A pause somebody set stays theirs."""
    with util.file_lock(lock_path()):
        p = resolve(text)
        data = _read()
        row = data["projects"][p.key]
        if not p.paused or p.pause_window:
            row.update(paused=True, stopped=False, pause_window=resets_at)
            _write(data)
        return _row(p.key, row)


def lift_window_pause(key: str, resets_at: str) -> bool:
    """Undo the pause set for that window, and only that one: False when a person has paused, stopped or resumed since."""
    with util.file_lock(lock_path()):
        data = _read()
        row = data["projects"].get(key) or {}
        if not row.get("paused") or not resets_at or row.get("pause_window") != resets_at:
            return False
        row.update(paused=False, stopped=False, pause_window="")
        _write(data)
        return True


def set_parent(text: str, parent: str | None) -> Project:
    """File a project under a top-level project (`parent` = its key, name or path), or None for top level.
    Checked and written under the one registry lock, so two moves cannot make a cycle between them."""
    with util.file_lock(lock_path()):
        p = resolve(text)
        data = _read()
        row = data["projects"][p.key]
        if parent is None:
            row.pop("parent", None)
        else:
            pkey = _parent_key(parent)
            _check_parent(data["projects"], p.key, pkey)
            row["parent"] = pkey
        _write(data)
        return _row(p.key, row)


def missing_parent(p: Project, projects: list[Project] | None = None) -> bool:
    """Does this row name a parent the registry no longer has? (The page then shows it at top level.)"""
    if not p.parent:
        return False
    return p.parent not in {q.key for q in (load() if projects is None else projects)}


def set_name(text: str, name: str, unique: bool = False) -> Project:
    """The display name only; the key stays (rename.apply calls this).
    `unique`: refuse a name another project has, checked and written under the one registry lock, so two
    renames to one name cannot both pass."""
    if not unique:
        return _update(text, name=name)
    with util.file_lock(lock_path()):
        p = resolve(text)
        data = _read()
        for key, row in data["projects"].items():
            if key != p.key and str(row.get("name", key)).lower() == name.lower():
                raise RegistryError(f"another project is already called {row.get('name', key)} ({row.get('root', key)})")
        data["projects"][p.key]["name"] = name
        _write(data)
        return _row(p.key, data["projects"][p.key])


def remove(text: str) -> Project:
    """Forget a project; its .agentrykit/ and state dir are untouched."""
    with util.file_lock(lock_path()):
        p = resolve(text)
        data = _read()
        del data["projects"][p.key]
        _write(data)
        return p


def forget_missing() -> list[Project]:
    """Forget every project whose folder no longer holds .agentrykit/config.toml (the web page's
    'N projects not found — Remove'). Checked again under the lock; a project that is back stays."""
    if not exists():
        return []
    with util.file_lock(lock_path()):
        data = _read()
        rows = data.get("projects") or {}
        gone = [_row(k, r) for k, r in rows.items() if _row(k, r).missing]
        for p in gone:
            del rows[p.key]
        if gone:
            _write(data)
        return gone


def rekey(old_key: str, root: str | os.PathLike) -> Project:
    """Point a row at the folder its project moved to (`ak projects relink`): the row is filed under the
    new folder's key and keeps its name, priority, pause and date. A row the new folder got meanwhile is
    replaced."""
    root = _main_root(root)
    key = util.project_id(root)
    with util.file_lock(lock_path()):
        data = _read()
        rows = data.setdefault("projects", {})
        if old_key not in rows:
            raise RegistryError(f"no registered project has the key '{old_key}'")
        row = dict(rows.pop(old_key), root=str(root))
        rows[key] = row
        for r in rows.values():           # its child projects follow it to the new key
            if r.get("parent") == old_key:
                r["parent"] = key
        _write(data)
        return _row(key, row)


def forget(root: str | os.PathLike) -> bool:
    """Drop the row for this root if there is one (`ak uninstall --purge`). No file = nothing to do."""
    if not exists():
        return False
    key = util.project_id(_main_root(root))
    with util.file_lock(lock_path()):
        data = _read()
        if key not in (data.get("projects") or {}):
            return False
        del data["projects"][key]
        _write(data)
        return True


def remove_if_empty() -> bool:
    """Delete the registry file and its lock once it lists no project and holds no [home] setting
    (`ak uninstall --purge` of the last project leaves nothing behind)."""
    if not exists():
        return False
    with util.file_lock(lock_path()):
        data = _read()
        if data.get("projects") or data.get("home"):
            return False
        path().unlink(missing_ok=True)
    lock_path().unlink(missing_ok=True)
    return True


def is_registered(root: str | os.PathLike) -> bool:
    if not exists():
        return False
    return util.project_id(_main_root(root)) in (_read().get("projects") or {})
