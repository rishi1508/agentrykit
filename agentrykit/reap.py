"""Idle-chat reap: close worker chats that sit idle, so they stop holding memory.

The watcher runs it every reap.every_seconds (2 min) when reap.enabled is on; `ak reap [--dry-run]` and the
board pane's palette ("Idle chats: close now / what would close") run it by hand. Team roles only: the top
chat (assistant or lead) and every solo role are never touched.

A chat is IDLE when no turn is running (no "esc to interrupt", no spinner timer, no helper-agent row) and its
screen has not changed since the last look. A background shell ("1 shell still running") is not a turn.

  * its ticket is back in the queue (requeued while the chat lived): closed at the first look, unless a turn runs.
  * its ticket is no longer in progress (review, done, parked, blocked) or gone: closed after reap.done_minutes (5).
  * no ticket (a chat someone opened by hand): closed after reap.untasked_minutes (60), never while its window is
    the one on a client's screen.
  * its ticket is still in progress: closed after reap.busy_minutes (120), or reap.busy_lowmem_minutes (15) when
    free memory is under limits.mem_floor_gb + reap.lowmem_margin_gb. Never when the ticket is P0 or a release, the
    chat has a background shell of its own running, a question is open on its screen, it waits for the usage limit's
    reset, or something under it holds or waits for a heavy slot.
    The ticket is requeued with a note; a fresh chat resumes from its notes.

Orphan heavy-queue waiters (jobs that outlived the chat that queued them) are stopped too, when
  * the chat that owns one runs on a Claude config dir listed in reap.lost_file, or
  * no chat owns it, it names tickets (T-n in its command line, folder, script, children or $reap.id_env) none of
    which is open or held by a live pane, it has waited 10+ min, and it is not a merge/gate (reap.spare_regex) or on
    a spare list (the slots spare list, reap.spare_file).
State: <state>/watch/reap.json (screen hash + idle-since per pane). Log: <state>/logs/reap.log + events.jsonl.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from agentrykit import procfs
from typing import Callable

from agentrykit._ccommon import cfg_get, log_event, mem_available_gb, state_dir

WORKING = re.compile(r"esc to interrupt|… \([0-9]+(h|m|s)|^\s*◯ .* [0-9]+[hms]( [0-9]+[ms])? · ")
DONE_AT = re.compile(r"done (\d{1,2}):(\d{2}) ?([ap]m)")
QUEUED = ("new", "triaged")                                 # board.QUEUED: free for dispatch
OPEN_FOR_JOBS = ("in-progress", "parked", "triaged", "new")   # a job of one of these is resumed, never stopped
ORPHAN_MIN_AGE_SEC = 600


def _sh(*a: str) -> str:
    try:
        return subprocess.run(list(a), capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _n(cfg: dict, key: str, default: float) -> float:
    v = cfg_get(cfg, key, None)
    try:
        return float(default if v in (None, "") else v)
    except (TypeError, ValueError):
        return float(default)


# ---------------------------------------------------------------- the host (processes, tmux); tests replace it

@dataclass
class Host:
    """Everything reap reads from or does to the machine, in one place so a test can fake all of it."""
    children: Callable[[str], list[str]] = lambda p: _sh("pgrep", "-P", p).split()
    capture: Callable[[str], str] = lambda pane: _sh("tmux", "-u", "capture-pane", "-p", "-t", pane)
    alive: Callable[[str], bool] = lambda p: procfs.alive(p)
    comm: Callable[[str], str] = lambda p: _proc(p, "comm").strip()
    cmdline: Callable[[str], str] = lambda p: _proc(p, "cmdline")
    cwd: Callable[[str], str] = lambda p: _cwd(p)
    environ: Callable[[str], list[str]] = lambda p: _proc(p, "environ").split("\0")
    parent: Callable[[str], str] = lambda p: _ppid(p)
    age: Callable[[str], float] = lambda p: _age(p)
    on_screen: Callable[[str], set] = lambda sess: set(_sh("tmux", "-u", "list-clients", "-F",
                                                           "#{session_name}:#{window_name}").split())
    kill: Callable[[str], None] = lambda p: subprocess.run(["kill", "-TERM", p], capture_output=True)
    unset_ticket: Callable[[str], None] = lambda pane: _unset_ticket(pane)
    read_file: Callable[[str], str] = lambda f: _read(f)
    now: Callable[[], float] = time.time
    mem_gb: Callable[[], float | None] = mem_available_gb


def _read(path: str) -> str:
    try:
        with open(path, "rb") as fh:
            return fh.read().decode(errors="ignore")
    except OSError:
        return ""


def _proc(p: str, name: str) -> str:
    try:
        return procfs.read(p, name).decode(errors="ignore")
    except OSError:
        return ""


def _cwd(p: str) -> str:
    try:
        return procfs.cwd(p)
    except OSError:
        return ""


def _ppid(p: str) -> str:
    try:
        return procfs.text(p, "stat").rsplit(")", 1)[1].split()[1]
    except (OSError, IndexError):
        return ""


def _age(p: str) -> float:
    try:
        return procfs.age(p)
    except (OSError, IndexError, ValueError):
        return 0.0


def _unset_ticket(pane: str) -> None:
    from agentrykit import launch as L
    subprocess.run(["tmux", "-u", "set", "-p", "-u", "-t", pane, L.OPT_TICKET], capture_output=True)


# ---------------------------------------------------------------- inputs

def team_roles(cfg: dict) -> set[str]:
    """Roles that run a fresh chat per ticket (kind team), minus the top chat."""
    from agentrykit import roles as R
    from agentrykit.roles import DEFAULTS
    top = R.top_role(cfg)
    out = set()
    for name, r in ((cfg.get("roles") or {}) if isinstance(cfg, dict) else {}).items():
        kind = (r or {}).get("kind") or DEFAULTS.get(name, {}).get("kind", "team")
        if kind == "team" and name != top:
            out.add(name)
    return out


def chat_panes(cfg: dict) -> list[dict]:
    """Every pane in this project's cockpit: pane, pid, window, ticket, role."""
    from agentrykit import launch as L
    rows = L.panes(cfg) or []
    return [{k: r.get(k, "") for k in ("pane", "pid", "window", "ticket", "role")} for r in rows]


def urgent(t: dict | None) -> bool:
    """P0 and release tickets keep their chat while they wait."""
    if not t:
        return False
    return t.get("priority") == "P0" or "[P0" in (t.get("title") or "") or t.get("category") == "release"


def _pid_lines(text: str) -> set[str]:
    """Pids in a queue/holder file: the first word of each line, when it is a number."""
    return {ln.split()[0] for ln in text.splitlines() if ln.split() and ln.split()[0].isdigit()}


def _paths(root: Path, cfg: dict, key: str) -> list[str]:
    v = cfg_get(cfg, key, []) or []
    out = []
    for p in ([v] if isinstance(v, str) else v):
        if p:
            q = Path(os.path.expanduser(str(p)))
            out.append(str(q if q.is_absolute() else root / q))
    return out


def queue_pids(root: Path, cfg: dict, host: Host, *, holders: bool) -> set[str]:
    """Pids waiting for a heavy slot (and, with `holders`, holding one): the kit's own slots plus
    reap.queue_files (waiters) and reap.hold_files (holders), for a project with its own queue script."""
    out: set[str] = set()
    try:
        from agentrykit import slots
        for kind, s in slots.status(root, cfg).items():
            out |= {str(w.get("pid")) for w in s.get("waiting", []) if w.get("pid")}
            if holders:
                out |= {str(h.get("pid")) for h in s.get("holders", []) if h.get("pid")}
    except Exception:  # noqa: BLE001 - no slots dir yet: nobody waits
        pass
    for f in _paths(root, cfg, "reap.queue_files") + (_paths(root, cfg, "reap.hold_files") if holders else []):
        out |= _pid_lines(host.read_file(f))
    return {p for p in out if host.alive(p)}


def waits_in_heavy_queue(roots: list[str], want: set[str], host: Host) -> bool:
    """True when a live process under one of these pids holds or waits for a heavy slot."""
    if not want:
        return False
    stack, seen = list(roots), set()
    while stack:
        p = stack.pop()
        if p in seen:
            continue
        seen.add(p)
        if p in want:
            return True
        stack += host.children(p)
    return False


def _chat_pids(pane_pid: str, host: Host) -> list[str]:
    """The chat processes of a pane: the pane's own process when it is claude (how the kit starts chats),
    else its children (a shell that runs claude)."""
    if not pane_pid or not host.alive(pane_pid):
        return []
    if host.comm(pane_pid) == "claude" or "claude" in host.cmdline(pane_pid).split("\0")[0]:
        return [pane_pid]
    return host.children(pane_pid)


def background(chat: list[str], host: Host) -> bool:
    """A background command or watch of the chat still runs. Claude Code runs each one as a shell of its own that loads
    the chat's shell snapshot; a chat's other children are its plugins' servers, which always run."""
    return any("/shell-snapshots/" in host.cmdline(c) for p in chat for c in host.children(p))


# ---------------------------------------------------------------- one pass

@dataclass
class Close:
    pane: str
    chat: str               # "<role>:<ticket>" or "<role>"
    why: str
    ticket: str = ""
    requeue: bool = False
    pids: list[str] = field(default_factory=list)
    idle_min: int = 0


def _first_look(tail: list[str], h: str, now: float) -> dict:
    """Claude Code prints "done 12:46 am" when its last turn ended: on the first look, idle since then."""
    m = DONE_AT.search(" ".join(tail))
    if not m:
        return {}
    hh = int(m.group(1)) % 12 + (12 if m.group(3) == "pm" else 0)
    t = time.mktime(time.localtime(now)[:3] + (hh, int(m.group(2)), 0, 0, 0, -1))
    return {"hash": h, "since": t if t <= now else t - 86400}


def find_idle(root: Path, cfg: dict, tickets: dict[str, dict], state: dict, host: Host,
              panes: list[dict] | None = None) -> tuple[list[Close], dict]:
    """Which chats to close. Returns (closes, new screen state). Changes nothing."""
    from agentrykit import dispatch as D
    from agentrykit import launch as L
    from agentrykit import watcher as W
    team = team_roles(cfg)
    now = host.now()
    sess = L.session_name(cfg)
    on_screen = host.on_screen(sess)
    floor = _n(cfg, "limits.mem_floor_gb", 4.0) + _n(cfg, "reap.lowmem_margin_gb", 2)
    mem = host.mem_gb()
    low_mem = mem is not None and mem < floor
    busy_limit = _n(cfg, "reap.busy_lowmem_minutes" if low_mem else "reap.busy_minutes", 15 if low_mem else 120) * 60
    done_limit = _n(cfg, "reap.done_minutes", 5) * 60
    untasked_limit = _n(cfg, "reap.untasked_minutes", 60) * 60
    heavy = None
    seen: dict = {}
    out: list[Close] = []
    for p in (chat_panes(cfg) if panes is None else panes):
        pane, win, tid, role = p["pane"], p["window"], p.get("ticket", ""), p.get("role", "")
        if role not in team:
            continue
        chat = _chat_pids(p.get("pid", ""), host)
        if not chat:
            continue
        screen = host.capture(pane)
        tail = [ln for ln in screen.splitlines() if ln.strip()][-14:]
        working = any(WORKING.search(ln) for ln in tail)
        h = hashlib.md5(screen.encode()).hexdigest()
        prev = state.get(pane, {})
        if not prev and not working:
            prev = _first_look(tail, h, now)
        since = prev.get("since", now) if (prev.get("hash") == h and not working) else now
        seen[pane] = {"hash": h, "since": since}
        idle = now - since
        if working:
            continue
        name = f"{role}:{tid}" if tid else role
        t = tickets.get(tid) if tid else None
        status = (t or {}).get("status", "")
        if tid and status == "in-progress":
            if idle < busy_limit or urgent(t):
                continue
            if background(chat, host):                  # a live background shell (a gate wait, a build): work
                continue
            if W.pending_prompt(screen) or D.waits_itself(screen):  # it waits for a person, or for the limit's reset
                continue
            if heavy is None:
                heavy = queue_pids(root, cfg, host, holders=True)
            if waits_in_heavy_queue(chat, heavy, host):  # waiting its turn for a heavy slot is work, not idleness
                continue
            out.append(Close(pane, name, f"{tid} in progress but its chat sat idle {idle / 60:.0f} min (waiting on a "
                                         "background job); requeued to free memory", tid, True, chat, round(idle / 60)))
        elif tid and status in QUEUED:
            # requeued while this chat lives: dispatch waits for it to go before a fresh chat starts, so close it
            # at the first look; a chat at a prompt or a dialog never retires by itself
            out.append(Close(pane, name, f"{tid} is back in the queue ({status}); its old chat was still open, so "
                                         "dispatch could not start a fresh one", tid, False, chat))
        elif tid:
            if idle < done_limit:
                continue
            out.append(Close(pane, name, f"{tid} is {status or 'gone from the board'}; its chat sat idle "
                                         f"{idle / 60:.0f} min", tid, False, chat))
        else:
            if idle < untasked_limit or f"{sess}:{win}" in on_screen:
                continue
            out.append(Close(pane, name, f"an untasked {role} chat sat idle {idle / 60:.0f} min", "", False, chat))
    for c in out:
        seen.pop(c.pane, None)
    return out, seen


def _ids(text: str) -> set[str]:
    return set(re.findall(r"T-\d+", text)) | {"T-" + x for x in re.findall(r"/t(\d{3,5})(?:run)?\b", text)}


def _spare_pids(root: Path, cfg: dict, host: Host) -> set[str]:
    out: set[str] = set()
    try:
        from agentrykit import slots
        out |= {str(p) for p in slots.spared(root)}
    except Exception:  # noqa: BLE001
        pass
    for f in _paths(root, cfg, "reap.spare_file"):
        text = host.read_file(f)
        m = re.search(r'^L="([^"]*)"', text, re.M)        # a shell script's L="pid pid" line, or one pid per line
        out |= set(m.group(1).split()) if m else _pid_lines(text)
    return out


def find_orphans(root: Path, cfg: dict, tickets: dict[str, dict], host: Host,
                 panes: list[dict] | None = None) -> list[tuple[str, str]]:
    """Heavy-queue waiters to stop: [(pid, why)]. Changes nothing."""
    pids = queue_pids(root, cfg, host, holders=False)
    if not pids:
        return []
    lost = set()
    for f in _paths(root, cfg, "reap.lost_file"):
        lost |= {os.path.expanduser(x) for x in host.read_file(f).split()}
    spare_re = cfg_get(cfg, "reap.spare_regex", "merge-to-main|gate|release-attest") or ""
    id_env = cfg_get(cfg, "reap.id_env", "E2E_NAME") or ""
    spared = None
    held = None
    out = []
    for p in sorted(pids):
        owner, q = None, p
        while q and q not in ("0", "1"):
            if host.comm(q) == "claude":
                owner = q
                break
            q = host.parent(q)
        why = None
        if owner:
            env = host.environ(owner)
            cdir = next((e.split("=", 1)[1] for e in env if e.startswith("CLAUDE_CONFIG_DIR=")),
                        os.path.expanduser("~/.claude"))
            if lost and cdir in lost:
                why = f"its chat runs on {cdir}, listed as lost in reap.lost_file"
        else:
            cwd = host.cwd(p)
            text = host.cmdline(p) + " " + cwd
            fam = text + " " + " ".join(host.cmdline(c) for c in host.children(p) if host.alive(c))
            script = next((os.path.join(cwd, w) for w in text.split("\0") if w.endswith(".sh")), None)
            if script:
                fam += " " + host.read_file(script)
            if spare_re and re.search(spare_re, fam):   # a merge/gate in flight is never touched
                continue
            ids = _ids(text)
            env_val = next((e.split("=", 1)[1] for e in host.environ(p) if id_env and e.startswith(id_env + "=")), "")
            ids |= set(re.findall(r"T-\d+", env_val)) | {"T-" + x for x in re.findall(r"(?<![\w-])t(\d{3,5})(?!\d)", env_val)}
            ids |= set(re.findall(r"T-\d+", fam))
            if spared is None:
                spared = _spare_pids(root, cfg, host)
            if held is None:
                held = {r.get("ticket") for r in (chat_panes(cfg) if panes is None else panes)
                        if r.get("ticket") and _chat_pids(r.get("pid", ""), host)}
            if (ids and p not in spared and host.age(p) > ORPHAN_MIN_AGE_SEC and not (ids & held)
                    and all(t in tickets and (tickets[t] or {}).get("status") not in OPEN_FOR_JOBS for t in ids)):
                # an id the board doesn't know is never proof its ticket is closed: spare the job (a stale
                # board made every newer ticket "unknown" and detached rigs of open tickets were stopped)
                why = (f"no chat owns it and none of {', '.join(sorted(ids))} is open "
                       f"(ids from cmdline, cwd, script body, {id_env or 'env'})")
        if why:
            out.append((p, why))
    return out


# ---------------------------------------------------------------- run

def _state_file(root: Path) -> Path:
    d = state_dir(root) / "watch"
    d.mkdir(parents=True, exist_ok=True)
    return d / "reap.json"


def _log(root: Path, msg: str, dry: bool) -> str:
    line = f"{time.strftime('%d %b %H:%M')} reap: {msg}"
    if not dry:
        d = state_dir(root) / "logs"
        d.mkdir(parents=True, exist_ok=True)
        with (d / "reap.log").open("a") as fh:
            fh.write(line + "\n")
    return line


def _kill_tree(p: str, host: Host) -> None:
    for c in host.children(p):
        _kill_tree(c, host)
    host.kill(p)


def run_once(root: Path, cfg: dict, *, dry: bool = False, host: Host | None = None,
             tickets: list[dict] | None = None, panes: list[dict] | None = None) -> list[str]:
    """One reap pass. Returns the log lines (what it closed, or would close with `dry`)."""
    host = host or Host()
    if tickets is None:
        from agentrykit import board as B
        tickets = B.board_for(root, cfg).all()
    by_id = {t["id"]: t for t in tickets}
    sf = _state_file(root)
    try:
        state = json.loads(sf.read_text())
    except (OSError, ValueError):
        state = {}
    closes, seen = find_idle(root, cfg, by_id, state, host, panes)
    lines = []
    board = None
    for c in closes:
        lines.append(_log(root, f"closing {c.chat} in {c.pane}: {c.why}", dry))
        if dry:
            continue
        if c.requeue:
            from agentrykit import board as B
            board = board or B.board_for(root, cfg)
            try:
                board.requeue(c.ticket, f"its chat sat idle {c.idle_min} min (waiting on "
                              "a background job) and was closed to free memory (ak reap); a fresh chat resumes from "
                              "these notes", by="reap")
            except Exception as e:  # noqa: BLE001 - a hold, or the ticket moved meanwhile: close anyway, say so
                lines.append(_log(root, f"could not requeue {c.ticket}: {e}", dry))
        host.unset_ticket(c.pane)
        for pid in c.pids:
            host.kill(pid)
        log_event(root, "reap", pane=c.pane, chat=c.chat, why=c.why, requeued=c.requeue)
    for pid, why in find_orphans(root, cfg, by_id, host, panes):
        lines.append(_log(root, f"stopping heavy-queue job {pid}: {why}", dry))
        if not dry:
            _kill_tree(pid, host)
            log_event(root, "reap_job", pid=int(pid), why=why)
    if not dry:
        tmp = sf.with_suffix(".tmp")
        tmp.write_text(json.dumps(seen))
        os.replace(tmp, sf)
    return lines


def due(root: Path, cfg: dict, at: float | None = None) -> bool:
    """The watcher's gate: reap.enabled, and reap.every_seconds since the last pass."""
    if cfg_get(cfg, "reap.enabled", False) is not True:
        return False
    at = time.time() if at is None else at
    stamp = state_dir(root) / "watch" / "reap.at"
    try:
        if at - float(stamp.read_text().strip() or 0) < _n(cfg, "reap.every_seconds", 120):
            return False
    except (OSError, ValueError):
        pass
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.write_text(f"{at}\n")
    return True


def watch_duty(root: Path, cfg: dict) -> list[str]:
    return run_once(root, cfg) if due(root, cfg) else []


# ---------------------------------------------------------------- the palette

def palette_run(ctx, dry: bool) -> str:
    from agentrykit._ccommon import load_config
    if ctx.root is None:
        return "Idle chats: open a project first"
    lines = run_once(ctx.root, load_config(ctx.root), dry=dry)
    head = "would close" if dry else "closed"
    text = "\n".join(lines) if lines else "reap: nothing to close"
    ctx.say(f"Idle chats ({head}):\n{text}")
    return ""


def palette_toggle(ctx, key: str, label: str) -> str:
    from agentrykit import config as C
    from agentrykit._ccommon import load_config
    if ctx.root is None:
        return f"{label}: open a project first"
    on = cfg_get(load_config(ctx.root), key, False) is True
    C.set_key(ctx.root, key, "false" if on else "true")
    ctx.say(f"{label}: {'off' if on else 'on'} (the watcher picks it up on its next tick)")
    return ""


# ---------------------------------------------------------------- CLI

def _cmd(a) -> int:
    from agentrykit._ccommon import load_config, repo_root
    root = repo_root()
    lines = run_once(root, load_config(root), dry=a.dry_run)
    print("\n".join(lines) if lines else "reap: nothing to close")
    return 0


def register(sub) -> None:
    p = sub.add_parser("reap", help="close idle worker chats (the watcher does this when reap.enabled)",
                       formatter_class=argparse.RawDescriptionHelpFormatter, description=__doc__)
    p.add_argument("--dry-run", action="store_true", help="print what it would close; change nothing")
    p.set_defaults(func=_cmd)
