"""Which Claude Code chat runs in a tmux pane: every interactive session registers itself in
`~/.claude/sessions/<pid>.json`, with its name and its tmux pane as "<session>:@<window>.%<pane>".

Nothing is ever sent through a session's messaging socket: Claude Code holds a message from a process it does not know
until the person approves it, and drops it after a few minutes, so the sender would take a lost message for a
delivered one.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path


def sessions_dir() -> Path:
    base = os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude")
    return Path(base) / "sessions"


def sessions_dirs() -> list[Path]:
    """Where Claude Code keeps its sessions here: this process's config dir, ~/.claude and ~/.claude* (the
    ticker may have been started without the chats' CLAUDE_CONFIG_DIR)."""
    out = [sessions_dir()]
    for d in [Path.home() / ".claude", *sorted(Path.home().glob(".claude*"))]:
        s = d / "sessions"
        if s.is_dir() and s not in out:
            out.append(s)
    return out


def _pane_id(pane: str) -> str:
    """tmux's %id of `pane` (a %id already, or any target tmux resolves); "" when tmux does not know it."""
    if pane.startswith("%"):
        return pane
    r = subprocess.run(["tmux", "-u", "display-message", "-p", "-t", pane, "#{pane_id}"],
                       capture_output=True, text=True)
    return (r.stdout or "").strip() if r.returncode == 0 else ""


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def session_for_pane(pane: str, sdir: Path | None = None, pane_id=_pane_id, alive=_alive) -> dict | None:
    """The live Claude Code session running in tmux `pane`: {"pid", "name"}; None if there is none. The newest when
    two claim the pane (a restart left the old file)."""
    pid_ = pane_id(pane)
    if not pid_:
        return None
    found = []
    for f in (f for s in ([sdir] if sdir else sessions_dirs()) if s.is_dir() for f in s.glob("*.json")):
        try:
            d = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(d, dict) or str(d.get("tmux", "")).rpartition(".")[2] != pid_:
            continue
        pid = d.get("pid")
        if isinstance(pid, int) and alive(pid):
            found.append((d.get("startedAt") or 0, pid, d.get("name", "")))
    if not found:
        return None
    _, pid, name = max(found, key=lambda x: x[:2])
    return {"pid": pid, "name": name}
