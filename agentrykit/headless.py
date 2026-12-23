"""Headless mode: worker chats without tmux (WSL, servers, CI boxes, people who don't use tmux).

    ak up --headless            # watcher + dispatch, then the status in this terminal (Ctrl-C leaves it running)
    ak config set launch.headless true   # the same for every start of this project

A headless worker is `claude -p` with the same lean flags, agent, MCP and env as a cockpit window, started
detached with its output (stream-json) in `<state>/logs/workers/<ticket>.jsonl`. Its run record
(`<state>/headless/<ticket>.json`: pid, cwd, log, ...) is what status, dispatch, `ak attach` and
`ak retire` read; the ticket's claim holds `pid:<pid>` where a cockpit worker holds its tmux pane id.
Dispatch treats a run whose pid is no longer a live claude like a closed pane: the ticket goes back
in the queue. Without tmux on PATH every worker is headless.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

from agentrykit import board as B

PANE_PREFIX = "pid:"


def runs_dir(state: Path) -> Path:
    return state / "headless"


def marker(state: Path) -> Path:
    """Set by `ak up --headless`, cleared by `ak down`: headless for this run of the team only."""
    return runs_dir(state) / "ON"


def enabled(cfg: dict, state: Path | None = None) -> bool:
    if os.environ.get("AGENTRYKIT_HEADLESS") == "1" or cfg.get("launch", {}).get("headless") is True:
        return True
    if not shutil.which("tmux"):
        return True
    return state is not None and marker(state).exists()


def record_path(state: Path, tid: str) -> Path:
    return runs_dir(state) / f"{tid}.json"


def log_path(state: Path, tid: str) -> Path:
    return state / "logs" / "workers" / f"{tid}.jsonl"


def read_record(state: Path, tid: str) -> dict | None:
    try:
        return json.loads(record_path(state, tid).read_text())
    except (OSError, ValueError):
        return None


def write_record(state: Path, rec: dict) -> None:
    f = record_path(state, rec["ticket"])
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(rec, indent=1))
    tmp.replace(f)


def alive(pid) -> bool:
    """A live claude process (a zombie or a reused pid running something else is not)."""
    from agentrykit import launch as L
    return str(pid).isdigit() and "claude" in L._cmdline(int(pid))


def records(state: Path) -> list[dict]:
    d = runs_dir(state)
    out = []
    for f in sorted(d.glob("T-*.json")) if d.is_dir() else []:
        try:
            out.append(json.loads(f.read_text()))
        except (OSError, ValueError):
            continue
    return out


def running(state: Path) -> list[dict]:
    """Live headless workers in the shape of launch.running_workers rows."""
    return [{"pane": PANE_PREFIX + str(r["pid"]), "pid": str(r["pid"]), "window": "", "ticket": r["ticket"],
             "role": r.get("role", ""), "account": r.get("account", ""), "name": r.get("name", ""),
             "headless": True} for r in records(state) if alive(r.get("pid"))]


def headless_argv(argv: list[str]) -> list[str]:
    """An interactive launch command -> the same chat in print mode, streaming JSON (one event per line)."""
    return [argv[0], "-p", "--output-format", "stream-json", "--verbose", *argv[1:]]


def start(root: Path, cfg: dict, role: str, *, ticket: str, account: str = "", model: str = "", effort: str = "",
          name: str = "", packet: Path | None = None, cwd: Path | None = None, popen=subprocess.Popen) -> str:
    """Start one detached headless worker; returns its claim id `pid:<pid>`."""
    from agentrykit import launch as L
    state = B.kit_state_dir(root)
    cwd = cwd or root
    msg = packet.read_text() if packet else ""
    argv, env = L.build_command(root, cfg, state, role, ticket=ticket, account=account, model=model, effort=effort,
                                name=name, message=msg, cwd=cwd, chat=True)
    if not shutil.which("claude", path=env.get("PATH")):
        raise L.LaunchError("claude is not on PATH")
    if cfg.get("launch", {}).get("pretrust", True):
        L.pretrust(root, env, record=state / "pretrusted.json")
    env["AGENTRYKIT_HEADLESS"] = "1"
    env["PYTHONPATH"] = L._kit_pythonpath()
    log = log_path(state, ticket)
    log.parent.mkdir(parents=True, exist_ok=True)
    with open(log, "ab") as out:
        p = popen(headless_argv(argv), cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=out,
                  stderr=subprocess.STDOUT, start_new_session=True)
    write_record(state, {"ticket": ticket, "role": role, "account": account, "name": name or "", "pid": p.pid,
                         "cwd": str(cwd), "log": str(log), "started": B.now()})
    return PANE_PREFIX + str(p.pid)


# ---------------------------------------------------------------- reading a worker's log
def session_id(log: Path) -> str:
    """The Claude session id of a headless run (its init event), for `claude --resume`."""
    sid = ""
    try:
        with open(log, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if isinstance(ev, dict) and ev.get("session_id"):
                    sid = ev["session_id"]
    except OSError:
        pass
    return sid


def render(line: str) -> str | None:
    """One stream-json event -> one readable line (None = nothing worth showing)."""
    try:
        ev = json.loads(line)
    except ValueError:
        return line.rstrip("\n") or None          # stderr text (an error before the JSON started)
    if not isinstance(ev, dict):
        return None
    kind = ev.get("type")
    if kind == "system" and ev.get("subtype") == "init":
        return f"· started ({ev.get('model', '?')}, session {ev.get('session_id', '?')})"
    if kind == "result":
        return f"· finished: {ev.get('subtype', '')}" + (f" (${ev['total_cost_usd']:.2f})"
                                                         if isinstance(ev.get("total_cost_usd"), (int, float)) else "")
    if kind not in ("assistant", "user"):
        return None
    out = []
    for part in (ev.get("message") or {}).get("content") or []:
        if not isinstance(part, dict):
            continue
        if kind == "assistant" and part.get("type") == "text" and part.get("text", "").strip():
            out.append(part["text"].strip())
        elif part.get("type") == "tool_use":
            arg = part.get("input") or {}
            hint = arg.get("command") or arg.get("file_path") or arg.get("pattern") or arg.get("description") or ""
            out.append(f"  > {part.get('name')} {str(hint).splitlines()[0][:100] if hint else ''}".rstrip())
    return "\n".join(out) or None
