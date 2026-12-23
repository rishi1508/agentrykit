"""Gate scripts outside the repo. A gate is often a script path, and a script outside the repo is in no git:
edited in place while a gate runs, bash reads the new text mid-run and the gate dies of a syntax error after
hundreds of green tests. So:

- every gate run uses a private copy of that script, taken when it starts (state dir, removed after);
- the kit keeps each one in its own git repo, `<data>/agentrykit/gate-versions/<project>/<script>`, one commit
  per change (when a gate starts and on `ak trust`); `ak doctor` says when the script changed since.

The script is the first word of the command, after `VAR=x` assignments and `nice`/`env` wrappers, when it names
an existing `#!` file outside the gate's checkout. A script in the repo is versioned by the repo itself, and the
checkout is the commit under test; a binary (a venv's python) must stay where it is. Anything else runs as before.
"""
from __future__ import annotations

import contextlib
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Iterator

from agentrykit import util
from agentrykit._ccommon import cfg_get, file_lock, log_event, state_dir

KEYS = ("commands.gate", "commands.gate_slim", "commands.gate_rerun", "commands.gate_bisect", "commands.pre_gate", "commands.main_check")
WRAPPERS = ("nice", "env")
_ARG_OPTS = ("-n", "--adjustment", "-u", "--unset", "-C", "--chdir")   # wrapper options that take a value


def versions_dir() -> Path:
    return util.xdg_data_home() / "agentrykit" / "gate-versions"


def find(cmd: str, cwd: Path, root: Path | None = None) -> tuple[Path, int, int] | None:
    """(script, start, end of its word in `cmd`) for an out-of-repo script the command runs first, else None."""
    from agentrykit.ownerstate import _words
    words = (_words(cmd or "") or [[]])[0]
    wrapped = False
    while words:
        w = words[0]
        if re.match(r"[A-Za-z_]\w*=", w):
            words = words[1:]
        elif w in WRAPPERS:
            words, wrapped = words[1:], True
        elif wrapped and w.startswith("-"):
            words = words[2:] if w in _ARG_OPTS else words[1:]
        else:
            break
    if not words or "/" not in words[0]:
        return None
    word = words[0]
    p = Path(os.path.expanduser(word))
    p = (cwd / p) if not p.is_absolute() else p
    try:
        with p.open("rb") as fh:
            if fh.read(2) != b"#!":
                return None
        real = p.resolve()
    except OSError:
        return None
    for d in (cwd, root):
        if d is not None and real.is_relative_to(Path(d).resolve()):
            return None
    m = re.search(r"(?<![^\s;&|(])" + re.escape(word) + r"(?![^\s;&|)])", cmd)
    return (real, m.start(), m.end()) if m else None


@contextlib.contextmanager
def snapshot(cmd: str, cwd: Path, into: Path, root: Path | None = None) -> Iterator[str]:
    """`cmd` with its script swapped for a copy in `into` (mode kept), removed after. A bash script is read as it
    runs, so the copy is what keeps an edit to the original out of a running gate."""
    hit = find(cmd, cwd, root)
    snap = None
    if hit:
        path, a, b = hit
        try:
            into.mkdir(parents=True, exist_ok=True)
            fd, name = tempfile.mkstemp(prefix=f"{path.name}.", dir=into)
            os.close(fd)
            snap = Path(name)
            shutil.copy2(path, snap)
            cmd = cmd[:a] + shlex.quote(str(snap)) + cmd[b:]
        except OSError:          # cannot copy: run the original, as before
            if snap:
                snap.unlink(missing_ok=True)
            snap = None
    try:
        yield cmd
    finally:
        if snap:
            snap.unlink(missing_ok=True)


def _project(root: Path, cfg: dict) -> str:
    return str(cfg_get(cfg, "project.name", "") or "").strip().replace("/", "-") or root.name


def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(versions_dir()), "-c", "user.name=agentrykit",
                           "-c", "user.email=agentrykit@localhost", "-c", "commit.gpgsign=false",
                           "-c", "core.hooksPath=/dev/null", *args], capture_output=True, text=True, check=True)


def _version(root: Path, cfg: dict, script: Path) -> None:
    rel = f"{_project(root, cfg)}/{script.name}"
    dest = versions_dir() / rel
    data = script.read_bytes()
    with file_lock(versions_dir().parent / "gate-versions.lock"):
        if not (versions_dir() / ".git").exists():
            versions_dir().mkdir(parents=True, exist_ok=True)
            _git("init", "-q")
        if dest.exists() and dest.read_bytes() == data:
            return
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(script, dest)
        _git("add", "--", rel)
        _git("commit", "-q", "-m", f"{_project(root, cfg)}: {script.name} at {time.strftime('%Y-%m-%d %H:%M:%S')}"
             f"\n\nsource: {script}", "--", rel)


def record(root: Path, cfg: dict, cmds: list[str] | None = None, cwd: Path | None = None) -> None:
    """Commit each out-of-repo gate script that changed since its last version. Never fails a gate: logs instead."""
    for cmd in cmds if cmds is not None else [str(cfg_get(cfg, k, "") or "") for k in KEYS]:
        try:
            hit = find(cmd, cwd or root, root)
            if hit:
                _version(root, cfg, hit[0])
        except Exception as e:  # noqa: BLE001 - versioning is a record, never a reason to stop a gate
            log_event(root, "gate_version_error", command=cmd[:200], error=f"{type(e).__name__}: {e}"[:300])


@contextlib.contextmanager
def prepared(root: Path, cfg: dict, cmd: str, cwd: Path) -> Iterator[str]:
    """What every gate-like run uses: version the script, then run a copy of it."""
    record(root, cfg, [cmd], cwd)
    with snapshot(cmd, cwd, state_dir(root) / "gate-scripts", root) as c:
        yield c


def changed(root: Path, cfg: dict) -> list[str]:
    """For ak doctor: one line per out-of-repo gate script that differs from its last version."""
    out: dict[Path, str] = {}
    for cmd in (str(cfg_get(cfg, k, "") or "") for k in KEYS):
        hit = find(cmd, root, root)
        if not hit or hit[0] in out:
            continue
        rel = f"{_project(root, cfg)}/{hit[0].name}"
        try:
            kept = (versions_dir() / rel).read_bytes()
        except OSError:
            kept = None
        if kept != hit[0].read_bytes():
            how = "changed since its last version" if kept is not None else "has no version yet"
            out[hit[0]] = f"{hit[0]} {how} (the next gate keeps it); history: git -C {versions_dir()} log -p {rel}"
    return list(out.values())
