"""Shared plumbing for the merge/slots/worktree/guard/watcher/tokens commands (owner: C).

Reads config through agentrykit.config when it is present, else straight from
.agentrykit/config.toml, always over the defaults below, so these commands work
before (or without) the rest of the kit.
"""
from __future__ import annotations

import contextlib
import datetime as _dt
import fcntl
import json
import os
import re
import subprocess
import tomllib
from pathlib import Path

CONFIG_REL = ".agentrykit/config.toml"
BRANCH_PREFIX = "agentrykit/"

# Defaults for every key C reads. agentrykit.config wins where it defines the same key.
DEFAULTS: dict = {
    "project": {"name": "", "main_branch": "main"},
    "commands": {
        "gate": "",                 # empty = `ak merge` refuses (nothing to prove the merge is safe)
        "gate_timeout_min": 60,
        "pre_gate": "",             # fast per-ticket check; {files} = changed files, space-separated
        "pre_gate_timeout_min": 10,
        "pre_merge": "",            # a hook just before the gate slot ({ticket} {branch}); failure only logged
        "worktree_setup": "",
        "release": "",
        "deploy": "",
    },
    "worktree": {"dir": "", "prune_idle_hours": 24},
    "merge": {"train_max": 8, "bisect": True, "mode": "local", "remote": "origin", "rebase_retries": 2},
    "limits": {
        "mem_floor_gb": 4,
        "heavy_slots": 1,
        "gate_slots": 1,
        "browser_slots": 1,
        "gate_max_hold_min": 90,
        "heavy_max_hold_min": 90,
        "browser_max_hold_min": 45,
        "emulator_slots": 1,
        "emulator_max_hold_min": 30,
        "kind_exclusions": [],
        "mem_floor_kinds": ["heavy"],
        "mem_floor_next_gb": 0,
        "hold_grace_min": 0,
    },
    "approvals": {               # true = the human must do or approve this; the guard blocks agents
        "push": True, "tag": True, "deploy": True, "release": True,
        "money": True, "messages": True, "settings": True, "delete_data": True,
    },
    "guard": {"extra_deny": [], "extra_allow_paths": []},
    "lead": {"notify": "auto", "tmux_target": "", "command": "", "digest_minutes": 15},
    "watcher": {
        "interval_sec": 30, "stuck_ticket_hours": 3, "no_merge_hours": 6,
        "gate_fail_streak": 2, "daily_line_hour": 9,
    },
    "budget": {"daily_usd_max": 0, "pace_target_pct": 80},
    "tokens": {"prices": {}},
}


def deep_merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def git(*args: str, cwd: str | Path | None = None, check: bool = True, raw: bool = False) -> str:
    """stdout, stripped. `raw=True` leaves it exactly as git wrote it: status output starts with a space
    (" M app.py") that strip() would eat, and `-z` output ends in NUL."""
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if check and r.returncode != 0:
        raise GitError(f"git {' '.join(args)}: {r.stderr.strip() or r.stdout.strip()}")
    return r.stdout if raw else r.stdout.strip()


class GitError(RuntimeError):
    pass


def repo_root(start: str | Path | None = None) -> Path:
    """The main checkout (not a linked worktree): parent of the common .git dir."""
    start = Path(start or os.getcwd())
    env = os.environ.get("AGENTRYKIT_ROOT")
    if env:
        return Path(env).resolve()
    common = git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=start)
    p = Path(common)
    return p.parent if p.name == ".git" else p


def toplevel(start: str | Path | None = None) -> Path:
    return Path(git("rev-parse", "--show-toplevel", cwd=start or os.getcwd()))


def load_config(root: Path) -> dict:
    data: dict = {}
    try:  # A's module, when it exists
        from agentrykit import config as _c  # type: ignore
        got = _c.load(root, required=False)
        data = got if isinstance(got, dict) else getattr(got, "data", {}) or {}
    except ImportError:
        data = {}
    if not data:
        f = root / CONFIG_REL
        if f.exists():
            data = tomllib.loads(f.read_text())
    cfg = deep_merge(DEFAULTS, data)
    cfg.setdefault("project", {})["root"] = str(root)   # launch.session_name keys the tmux session by folder
    return cfg


def cfg_get(cfg: dict, dotted: str, default=None):
    cur = cfg
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return default
        cur = cur[part]
    return cur


def state_dir(root: Path) -> Path:
    """Per-project state outside the repo (util.state_dir), shared by every worktree."""
    env = os.environ.get("AGENTRYKIT_STATE_DIR") or os.environ.get("AGENTRYKIT_STATE")
    if env:
        try:
            from agentrykit import util as _u
            if not _u.env_owns(root):    # another project's chat: its state dir is not this project's
                env = None
        except Exception:
            pass
    if env:
        d = Path(env)
    else:
        try:
            from agentrykit import util as _u
            d = _u.state_dir(root)
        except Exception:
            base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
            d = base / "agentrykit" / root.name
    d.mkdir(parents=True, exist_ok=True)
    return d


@contextlib.contextmanager
def file_lock(path: Path, blocking: bool = True):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
    except BlockingIOError:
        os.close(fd)
        raise
    try:
        yield fd
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def now() -> _dt.datetime:
    return _dt.datetime.now(_dt.timezone.utc)


def iso(t: _dt.datetime | None = None) -> str:
    return (t or now()).isoformat(timespec="seconds")


def log_event(root: Path, kind: str, **fields) -> dict:
    """Append one event to state/events.jsonl. The watcher and `ak tokens` read it."""
    ev = {"ts": iso(), "kind": kind, **fields}
    f = state_dir(root) / "events.jsonl"
    with file_lock(f.with_suffix(".lock")):
        with f.open("a") as fh:
            fh.write(json.dumps(ev, sort_keys=True) + "\n")
    return ev


def read_events(root: Path, since: _dt.datetime | None = None, kind: str | None = None) -> list[dict]:
    """The logged events, oldest first. With `kind`, only those; other lines are not even parsed."""
    f = state_dir(root) / "events.jsonl"
    out = []
    if not f.exists():
        return out
    for line in f.read_text().splitlines():
        if kind and kind not in line:
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if kind and ev.get("kind") != kind:
            continue
        if since and parse_ts(ev.get("ts", "")) < since:
            continue
        out.append(ev)
    return out


def parse_ts(s: str) -> _dt.datetime:
    try:
        t = _dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return _dt.datetime.min.replace(tzinfo=_dt.timezone.utc)
    return t if t.tzinfo else t.replace(tzinfo=_dt.timezone.utc)


TICKET_RE = re.compile(r"^[A-Za-z][A-Za-z0-9]*-\d+$")


def ticket_branch(ticket: str) -> str:
    return ticket if "/" in ticket else BRANCH_PREFIX + ticket


def board_note(root: Path, ticket: str | None, text: str) -> bool:
    """Put a note on the ticket through B's board, if the ticket exists there."""
    if not ticket:
        return False
    try:
        from agentrykit.board import board_for  # type: ignore
        board_for(root).update(ticket, note=text, by="ak")
        return True
    except Exception:
        return False


def mem_available_gb() -> float | None:
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) / 1024 / 1024
    except OSError:
        pass
    return None
