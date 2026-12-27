"""Cockpit: one tmux session per project.

    ak cockpit [up] [--no-attach]   # top window: the top chat | live board over the task box; workers get a window each
    ak cockpit status               # running workers, queue, review/blocked counts (also writes STATUS.md)
    ak cockpit down                 # close this project's session (only it)

The machine ticker (`ak home tick`) starts the top chat on demand with `start_top` and closes it after
`lead.idle_close_min` idle minutes; the next start reads the board, so nothing is lost.

The top chat is the one the owner talks to: "{project}'s Assistant" (solo, or any setup with the assistant
role on), else "{project} Lead"; its window is named after its role. With `lead.mode = "none"` (or neither
role) the left pane is a plain shell: the human reviews with `ak board list --status review`.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from agentrykit import procfs
from agentrykit import board as B
from agentrykit import cockpitbar as CB
from agentrykit import launch as L
from agentrykit import roles as R


def lead_enabled(cfg: dict) -> bool:
    """A top chat runs (lead.mode configures the top chat, whatever its role)."""
    return cfg.get("lead", {}).get("mode", "chat") != "none" and R.top_role(cfg) in cfg.get("roles", {})


def up(root: Path, cfg: dict) -> list[str]:
    """Create the session if it is missing. Returns what it did."""
    did = []
    sess = L.session_name(cfg)
    exists = L.has_session(cfg)
    for line in R.migrate_top_role(root):
        did.append(f"migrated {line}")
    top = R.top_role(cfg)
    names = L.tmux("list-windows", "-t", f"={sess}", "-F", "#{window_name}").split() if exists else []
    if top in names and CB.HOME_TAB not in names:       # an older cockpit named it after the role
        L.tmux("rename-window", "-t", f"={sess}:{top}", CB.HOME_TAB, check=False)
        names = [CB.HOME_TAB if n == top else n for n in names]
    if CB.HOME_TAB not in names:
        from agentrykit import up as UP
        UP.opened(B.kit_state_dir(root, cfg))
        env = _pane_env(root)
        if lead_enabled(cfg):
            name = R.top_chat_name(cfg, root.name)
            cmd = [sys.executable, "-m", "agentrykit", "launch", top, "--here", "--name", name]
            did.append(f"started {name}")
        else:
            cmd = [os.environ.get("SHELL", "/bin/sh")]
            did.append("top pane is a shell (lead.mode = none): review with `ak board list --status review`")
        if exists:
            head = ["new-window", "-d", "-t", f"={sess}:"]
        else:
            head = ["new-session", "-d", "-s", sess]
            did.insert(0, f"created tmux session {sess}")
            did.append(f"Change anything: press s (on the board pane), or just ask {R.top_chat_name(cfg, root.name)}.")
        pane = L.tmux(*head, "-n", CB.HOME_TAB, "-c", str(root), "-P", "-F", "#{pane_id}", *env, *cmd).strip()
        if lead_enabled(cfg):
            L.tmux("set-option", "-p", "-t", pane, L.OPT_ROLE, top, check=False)
        _board_pane(root, pane, env, cfg)
        if sys.stdin.isatty() and sys.stdout.isatty():   # a person ran it; the ticker's restart must not pull
            L.tmux("select-window", "-t", f"={sess}:{CB.HOME_TAB}", check=False)   # anyone off the window they watch
    elif lead_enabled(cfg) and (fixed := repair_top(root, cfg)):
        did += fixed
    elif not _has_board_pane(sess, top):
        env = _pane_env(root)
        for p, cmd in _top_panes(sess, top):        # the board comes back with its own pane under it:
            if _is_lower(cmd):                      # an old one left open would be a second one
                L.tmux("kill-pane", "-t", p, check=False)
        _board_pane(root, f"={sess}:{CB.HOME_TAB}", env, cfg)
        did.append("board pane is back")
    elif not any(_is_lower(cmd) for _, cmd in _top_panes(sess, top)) and _board_pane_id(sess, top):
        _lower_pane(root, _board_pane_id(sess, top), _pane_env(root), cfg)
        did.append("the pane under the board is back")
    did += swap_box(root, cfg)
    if L.ensure_status_window(sess, root, _pane_env(root)):
        did.append("status tab is open (Alt+2)")
    L.own_session(sess, L.project_label(cfg))
    made = CB.ensure_role_tabs(sess, [r for r in cfg.get("roles", {}) if r != top], str(root))
    if made:
        did.append("role tabs: " + ", ".join(made))
    if (w := _ensure_watcher(root)):
        did.append(w)
    return did


def _ensure_watcher(root: Path) -> str:
    """The cockpit's watcher, however the cockpit opened (not only `ak up`): without it no chat that
    died is started again and nothing is dispatched or delivered. "" when it already runs."""
    if os.environ.get("AGENTRYKIT_NO_AUTOWATCH"):
        return ""
    from . import watcher
    try:
        return "" if watcher.running_pid(root) else watcher.start(root)
    except Exception as e:   # noqa: BLE001 - the cockpit still opens; `ak status` and doctor show the watcher
        return f"watcher not started: {e}"


def _pane_env(root: Path) -> list[str]:
    env = {"PYTHONPATH": L._kit_pythonpath(), "AGENTRYKIT_ROOT": str(root), **L.mode47_env(), **L.utf8_env()}
    return [x for k, v in env.items() for x in ("-e", f"{k}={v}")]


BOARD_PANE = ("board", "list", "--watch", "5")
TASK_BOX = ("board", "taskbox")                             # under the board when no top chat takes tasks
METER = ("home", "panel", "usage", "--watch", "5")          # under it else: Claude left and this computer
BOARD_TITLE = "Your tasks"
BOX_TITLE = "Mode (⇧Tab) · new task"

# The home tab's right side: (columns, rows of the pane under the board), by the window's size. The chat takes the rest.
WIDE_AT, TALL_AT = 160, 40
SIDE_W, BOARD_W = 37, 24        # as wide as Home's own side pane; 24 in a narrow window (chat 109 of 134)


def side(window_w: int, window_h: int, meter: bool = True) -> tuple[int, int]:
    if not meter:
        return BOARD_W, 9
    wide = window_w >= WIDE_AT
    return SIDE_W if wide else BOARD_W, (16 if wide else 18) if window_h >= TALL_AT else 10


def _window(target: str) -> tuple[int, int]:
    f = L.tmux("display-message", "-p", "-t", target, "#{window_width} #{window_height}", check=False).split()
    return (int(f[0]), int(f[1])) if len(f) == 2 and all(x.isdigit() for x in f) else (0, 0)


def chat_width(target: str) -> str:
    """Columns for the top chat left of the board in `target`'s window: all but the board and its border."""
    w, h = _window(target)
    return str(max(w - side(w, h)[0] - 1, w // 2)) if w else "80%"


def _board_pane(root: Path, target: str, env: list[str], cfg: dict) -> None:
    """The live board on the right, and under it how much Claude is left and how busy the computer is."""
    bp = L.tmux("split-window", "-h", "-d", "-l", str(side(*_window(target), lead_enabled(cfg))[0]), "-t", target, "-c", str(root),
                "-P", "-F", "#{pane_id}", *env, sys.executable, "-m", "agentrykit", *BOARD_PANE).strip()
    if bp:
        L.tmux("select-pane", "-t", bp, "-T", BOARD_TITLE, check=False)
        _lower_pane(root, bp, env, cfg)


def _lower_pane(root: Path, board_pane: str, env: list[str], cfg: dict) -> None:
    meter = lead_enabled(cfg)
    pane = L.tmux("split-window", "-v", "-d", "-l", str(side(*_window(board_pane), meter)[1]), "-t", board_pane, "-c", str(root),
                  "-P", "-F", "#{pane_id}", *env, sys.executable, "-m", "agentrykit", *(METER if meter else TASK_BOX)).strip()
    if pane:
        if not meter:                   # the meter names itself: the mode is its title
            L.tmux("select-pane", "-t", pane, "-T", BOX_TITLE, check=False)
        _keep_sizes(board_pane, pane, meter)


def _keep_sizes(board_pane: str, pane: str, meter: bool) -> None:
    """tmux spreads a window resize over every pane, so a cockpit made at 80 columns and shown at 200 would get a
    84-column board; the right side keeps its size (`side`) at any window's. Only a resize re-applies it: a drag stays."""
    size = lambda w, h: (f"resize-pane -t {board_pane} -x {w} ; resize-pane -t {pane} -y {h}")  # noqa: E731
    if not meter:
        hook = size(*side(0, 0, False))
    else:
        by_height = lambda w: (f'if-shell -F -t {board_pane} "#{{e|>=:#{{window_height}},{TALL_AT}}}" '  # noqa: E731
                               f'{{ {size(*side(w, TALL_AT))} }} {{ {size(*side(w, 0))} }}')
        hook = (f'if-shell -F -t {board_pane} "#{{e|>=:#{{window_width}},{WIDE_AT}}}" '
                f'{{ {by_height(WIDE_AT)} }} {{ {by_height(0)} }}')
    L.tmux("set-hook", "-w", "-t", board_pane, "window-resized", hook, check=False)


def swap_box(root: Path, cfg: dict) -> list[str]:
    """An older cockpit has the task box under its board: put the meter there, in the same pane, and give
    the right side its new size. Not while something is typed in the box or its pane is being read."""
    if not lead_enabled(cfg):
        return []
    sess, top = L.session_name(cfg), R.top_role(cfg)
    board, under = _board_pane_id(sess, top), _top_panes(sess, top)
    _taller(board, next((p for p, cmd in under if " ".join(METER[:3]) in cmd), ""))
    box = next((p for p, cmd in under if " ".join(TASK_BOX) in cmd), "")
    if not board or not box or not _box_at_rest(box):
        return []
    L.tmux("respawn-pane", "-k", "-t", box, "-c", str(root), *_pane_env(root), sys.executable, "-m", "agentrykit", *METER, check=False)
    _keep_sizes(board, box, True)
    w, h = side(*_window(board))
    L.tmux("resize-pane", "-t", board, "-x", str(w), check=False)
    L.tmux("resize-pane", "-t", box, "-y", str(h), check=False)
    return ["Claude left and this computer now stand under the board"]


def _taller(board: str, meter: str) -> None:
    """The computer has two parts more; a meter opened before that gets the rows for them."""
    if not board or not meter:
        return
    h = side(*_window(board))[1]
    if L.tmux("display-message", "-p", "-t", meter, "#{pane_height}", check=False).strip() == str(h - 2) and h > 10:
        _keep_sizes(board, meter, True)
        L.tmux("resize-pane", "-t", meter, "-y", str(h), check=False)


def _box_at_rest(box: str) -> bool:
    from agentrykit.taskbox import PROMPT
    if L.tmux("display-message", "-p", "-t", box, "#{pane_in_mode}", check=False).strip() == "1":
        return False
    shown = L.tmux("capture-pane", "-p", "-t", box, check=False)
    return not shown.rpartition(PROMPT.strip())[2].strip() if PROMPT.strip() in shown else not shown.strip()


def _is_lower(cmd: str) -> bool:
    """The pane under the board: the meter, or the task box."""
    return " ".join(TASK_BOX) in cmd or " ".join(METER[:3]) in cmd


def _is_side(cmd: str) -> bool:
    return " ".join(BOARD_PANE[:3]) in cmd or _is_lower(cmd)


def _top_panes(sess: str, top: str) -> list[tuple[str, str]]:
    """(pane id, start command) of each pane in the top window."""
    rows = L.tmux("list-panes", "-s", "-t", f"={sess}", "-F",
                  "#{window_name}" + L.SEP + "#{pane_id}" + L.SEP + "#{pane_start_command}", check=False)
    out = []
    for r in rows.splitlines():
        w, _, rest = r.partition(L.SEP)
        pid, _, cmd = rest.partition(L.SEP)
        if w in (CB.HOME_TAB, top):   # older cockpits named it after the top role
            out.append((pid, cmd))
    return out


def _has_board_pane(sess: str, top: str) -> bool:
    """Is the live board still open in the top window? (q or Ctrl-C on it closes the pane.)"""
    return any(" ".join(BOARD_PANE[:3]) in cmd for _, cmd in _top_panes(sess, top))


def _board_pane_id(sess: str, top: str) -> str:
    return next((p for p, cmd in _top_panes(sess, top) if " ".join(BOARD_PANE[:3]) in cmd), "")


# ---------------------------------------------------------------- the top chat comes back in place

CLOSING_OPT = "@ak_closing"     # set on the top window by the idle close: its chat is going away on purpose
SUSPENDED = "Claude Code has been suspended"
_PANE_FMT = ("window_name", "window_id", "pane_id", "pane_pid", "pane_dead", "pane_start_command", "pane_current_command")


def _panes(sess: str) -> list[dict]:
    fmt = L.SEP.join("#{" + k + "}" for k in _PANE_FMT) + L.SEP + "#{" + L.OPT_ROLE + "}" + L.SEP + "#{" + L.OPT_TICKET + "}"
    out = []
    for line in L.tmux("list-panes", "-s", "-t", f"={sess}", "-F", fmt, check=False).splitlines():
        f = line.split(L.SEP)
        if len(f) == len(_PANE_FMT) + 2:
            out.append(dict(zip(_PANE_FMT + ("role", "ticket"), f)))
    return out


def is_top_chat(p: dict, top: str) -> bool:
    """A pane running the top role's own chat (not the board, the pane under it or a worker)."""
    if p.get("ticket") or _is_side(p["pane_start_command"]):
        return False
    return p.get("role") == top or f"agentrykit launch {top} " in p["pane_start_command"] + " "


def top_plan(panes: list[dict], top: str) -> dict:
    """Pure. What the top window needs: {"ok"} when its chat runs in it; {"join": pane} when the chat runs in
    another window (an `ak launch` by hand); {"start": board pane} when no chat runs at all; {"none"} when
    there is no top window or it is closing (idle close) or has no board pane to sit beside. "dead" lists dead
    chat panes to clear, "extra" any further live chat panes (the chat must never be open twice)."""
    named = [p for p in panes if p["window_name"] in (CB.HOME_TAB, top)]    # older cockpits named it after the role
    boards = [p for p in named if " ".join(BOARD_PANE[:3]) in p["pane_start_command"]]
    wid = (boards or named or [{"window_id": ""}])[0]["window_id"]     # the top tab: the one with the board
    win = [p for p in panes if p["window_id"] == wid]
    live = [p for p in panes if is_top_chat(p, top) and p["pane_dead"] != "1"]
    dead = [p["pane_id"] for p in panes if is_top_chat(p, top) and p["pane_dead"] == "1"]
    board = boards[0]["pane_id"] if boards else ""
    home = [p for p in live if p["window_id"] == wid]
    if home:
        return {"do": "ok", "dead": dead, "extra": [p["pane_id"] for p in live if p is not home[0]]}
    if not win or not board or any(p.get("closing") for p in win):
        return {"do": "none", "dead": [], "extra": []}
    if live:
        return {"do": "join", "pane": live[0]["pane_id"], "board": board, "dead": dead,
                "extra": [p["pane_id"] for p in live[1:]]}
    return {"do": "start", "board": board, "dead": dead, "extra": []}


def _closing(sess: str, top: str) -> bool:
    return any(L.tmux("show-options", "-wqv", "-t", f"={sess}:{w}", CLOSING_OPT, check=False).strip()
               for w in (CB.HOME_TAB, top))


def repair_top(root: Path, cfg: dict, *, account: str = "", message_file: str = "", wait_pid: str = "") -> list[str]:
    """Put the top chat back LEFT of the board in its own window, resuming its same chat: join a stray chat pane
    in, or start the chat there when none runs. Clears dead and duplicate chat panes. [] when nothing to do."""
    sess, top = L.session_name(cfg), R.top_role(cfg)
    panes = _panes(sess)
    if _closing(sess, top):
        for p in panes:
            if p["window_name"] in (CB.HOME_TAB, top):
                p["closing"] = True
    plan = top_plan(panes, top)
    did = []
    for pid in plan["dead"] + plan["extra"]:
        L.tmux("kill-pane", "-t", pid, check=False)
        did.append(f"closed a {'dead' if pid in plan['dead'] else 'second'} {top} chat pane")
    name = R.top_chat_name(cfg, root.name)
    if plan["do"] == "join":
        L.tmux("join-pane", "-f", "-h", "-b", "-l", chat_width(plan["board"]), "-s", plan["pane"], "-t", plan["board"],
               check=False)
        did.append(f"{name} is back in its own tab (moved from another window)")
    elif plan["do"] == "start":
        cmd = [sys.executable, "-m", "agentrykit", "launch", top, "--here", "--name", name]
        if account:
            cmd += ["--account", account]
        if message_file:
            cmd += ["--message-file", message_file]
        if wait_pid:          # the old chat must be gone before the same chat is resumed
            from agentrykit.chatpane import WAIT_OLD
            cmd = ["sh", "-c", WAIT_OLD, wait_pid, *cmd]
        pane = L.tmux("split-window", "-f", "-h", "-b", "-l", chat_width(plan["board"]), "-t", plan["board"], "-c", str(root), "-P", "-F",
                      "#{pane_id}", *_pane_env(root), *cmd).strip()
        if pane:
            for opt, v in ((L.OPT_ROLE, top), (L.OPT_NAME, name), (L.OPT_ACCOUNT, account)):
                if v:
                    L.tmux("set-option", "-p", "-t", pane, opt, v, check=False)
            pid = L.tmux("display-message", "-p", "-t", pane, "#{pane_pid}", check=False).strip()
            if pid:
                L.tmux("set-option", "-p", "-t", pane, L.OPT_PID, pid, check=False)
        did.append(f"restarted {name} in place (same chat)")
    return did


def place_top(root: Path, cfg: dict, *, account: str = "", message_file: str = "") -> str:
    """`ak launch <top role>` from anywhere: the top chat only ever runs LEFT of the board in the home
    tab. Running already: nothing new (its pane id comes back); dead, stopped for good or in another window:
    repaired in place. Never a new window or a second chat. Returns the chat's pane id ("" when none)."""
    sess, top = L.session_name(cfg), R.top_role(cfg)
    if not L.has_session(cfg) or top_plan(_panes(sess), top)["do"] == "none":
        up(root, cfg)                   # no cockpit, or a home tab without its board: build them first
    repair_top(root, cfg, account=account, message_file=message_file)
    for p in _panes(sess):
        if is_top_chat(p, top) and p["pane_dead"] != "1" and p["window_name"] in (CB.HOME_TAB, top):
            return p["pane_id"]
    return ""


def _proc_state(pid: str) -> str:
    try:
        return procfs.text(int(pid), "stat").rsplit(")", 1)[1].split()[0]
    except (OSError, ValueError, IndexError):
        return ""


def wake_stopped(cfg: dict) -> list[str]:
    """A kit chat stopped (kill -STOP, state T) or sitting in Claude Code's own Ctrl+Z "suspended" screen gets
    SIGCONT: a cockpit pane has no shell to `fg` it, so it would wait for ever."""
    import signal
    did = []
    for p in _panes(L.session_name(cfg)):
        if p["pane_dead"] == "1" or ("claude" not in p["pane_current_command"]
                                     and "agentrykit launch " not in p["pane_start_command"]):
            continue
        if _is_side(p["pane_start_command"]):
            continue
        stopped = _proc_state(p["pane_pid"]) == "T"
        if not stopped:
            tail = L.tmux("capture-pane", "-p", "-t", p["pane_id"], "-S", "-6", check=False)
            stopped = SUSPENDED in tail and "fg" in tail.split(SUSPENDED, 1)[1][:80]
        if stopped:
            try:
                os.kill(int(p["pane_pid"]), signal.SIGCONT)
                did.append(f"woke the {p['role'] or p['window_name']} chat (it was stopped)")
            except (OSError, ValueError):
                pass
    return did


REPAIR_CAP = (3, 600)     # at most 3 in-place restarts of the top chat in 10 minutes (a chat that dies at once)


def keep_top(root: Path, cfg: dict, now: float | None = None) -> list[str]:
    """The watcher's duty, every tick: wake a stopped chat, and bring a dead top chat back in place."""
    import json
    import time
    if not L.has_session(cfg):
        return []
    did = wake_stopped(cfg)
    if not lead_enabled(cfg):
        return did
    did += swap_box(root, cfg)
    now = time.time() if now is None else now
    f = B.kit_state_dir(root, cfg) / "watch" / "top-restarts.json"
    try:
        times = [t for t in json.loads(f.read_text()) if now - t < REPAIR_CAP[1]]
    except (OSError, ValueError, TypeError):
        times = []
    plan = top_plan(_panes(L.session_name(cfg)), R.top_role(cfg))
    if plan["do"] == "start" and len(times) >= REPAIR_CAP[0]:
        return did + [f"top chat died {REPAIR_CAP[0]} times in {REPAIR_CAP[1] // 60} min; left alone"]
    fixed = repair_top(root, cfg) if plan["do"] in ("join", "start") or plan["dead"] or plan["extra"] else []
    if plan["do"] == "start" and fixed:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps(times + [now]))
    return did + fixed


def restart_top(root: Path, cfg: dict, message_file: str = "") -> str:
    """"Restart Assistant": stop the top chat wherever it runs and start it again in place, same chat
    (`message_file`: its first message, e.g. after `ak lead adopt`)."""
    if not lead_enabled(cfg):
        return "no top chat is configured (lead.mode = none)"
    if not L.has_session(cfg):
        return "\n".join(up(root, cfg)) or "started"
    sess, top = L.session_name(cfg), R.top_role(cfg)
    old = "0"
    for p in _panes(sess):
        if is_top_chat(p, top):
            if p["pane_dead"] != "1" and p["pane_pid"].isdigit():
                old = p["pane_pid"]
            L.tmux("kill-pane", "-t", p["pane_id"], check=False)
    return ("\n".join(repair_top(root, cfg, wait_pid=old, message_file=message_file)) or "\n".join(up(root, cfg))
            or "nothing to restart")


def start_top(root: Path, cfg: dict) -> list[str]:
    """Start only the top chat, detached (the machine ticker's on-demand start).
    Creates the session when it is missing; never attaches. [] when no top chat is configured."""
    if not lead_enabled(cfg):
        return []
    return up(root, cfg)


def _last_launch_failure(t: dict) -> str:
    """The error of the latest launch failure on this ticket, when it is the latest thing that happened to it."""
    for n in reversed(t.get("notes") or []):
        text = n.get("text", "")
        if text.startswith("status "):      # the block that follows a failure is part of the same story
            continue
        if "launch failed:" in text:
            return text[text.index("launch failed:"):]
        return ""
    return ""


def blocked_question(t: dict) -> str:
    """What a blocked ticket is waiting on: its latest note that is not a bare status change."""
    for n in reversed(t.get("notes") or []):
        text = (n.get("text") or "").strip()
        if text and not text.startswith("status "):
            return " ".join(text.split())
    return ""


def status(root: Path, cfg: dict) -> str:
    key = B.ticket_key(cfg)
    K = lambda tid: B.shown(tid, key)  # noqa: E731
    from agentrykit import headless as H
    state = B.kit_state_dir(root)
    board = B.Board(state)
    ts = board.all()
    workers = L.running_workers(cfg)
    count = lambda st: sum(1 for t in ts if t["status"] == st)
    mode = (f"headless (no tmux): workers run `claude -p`, output in {H.log_path(state, 'T-n').parent}"
            if H.enabled(cfg, state) else
            f"session {L.session_name(cfg)}: {'up' if L.has_session(cfg) else 'down'}")
    from agentrykit import rename as RN
    name = cfg.get('project', {}).get('name') or root.name
    was = RN.formerly(root, name)
    from agentrykit import needs, stop, term
    lines = [f"# {name}{f' (formerly {was})' if was else ''}: {term.local_hm(B.now())}", mode,
             f"queued {len(board.queued())} · in-progress {count('in-progress')} · review {count('review')} · "
             f"blocked {count('blocked')} · parked {count('parked')}",
             f"workers {len(workers)}/{cfg.get('limits', {}).get('max_chats', '?')}:"]
    lines += [f"  {w['pane']}  {w['ticket']:7} {w['role']:10} {w.get('account') or '-'}  {w.get('name', '')}"
              for w in workers] or ["  (none)"]
    from agentrykit import budget
    from agentrykit import cloud
    lines[3:3] = [budget.status_line(root, cfg, state)] + budget.ticket_lines(root, cfg, state) + cloud.status_lines(root)
    sock = L.socket_problem()
    if sock:
        lines.insert(2, f"WARNING: {sock}")
    from agentrykit import watcher
    sync = watcher.sync_problem(state)
    if sync:
        lines.insert(2, f"WARNING: board sync failed: {sync}")
    failed = [t for t in board.queued() if _last_launch_failure(t)]
    if failed:
        lines += ["launch failed (queued, retried on the next dispatch):"] + [
            f"  {t['id']} {_last_launch_failure(t)[:90]}" for t in failed]
    from agentrykit import dispatch as D
    from agentrykit.util import boot_id
    live, boot = L.live_panes(cfg), boot_id()
    gone = [t for t in ts if D.chat_gone(t, live, boot)]
    if gone:
        lines += ["no chat (in progress, but its chat is gone: a reboot or a closed pane; `ak up` requeues it):"] + [
            f"  {t['id']} {t['title'][:70]}" for t in gone]
    looping = [(t, D.restarts(t)[0]) for t in board.queued()]
    looping = [(t, n) for t, n in looping if n >= D.LOOPING_FROM and not _last_launch_failure(t)]
    if looping:
        most = D.max_restarts(cfg)
        lines += ["looping (its chat keeps dying; blocked for you at the last try):"] + [
            f"  {t['id']} its chat died {n} of {most}: {t['title'][:60]}" for t, n in looping]
    blocked = [t for t in ts if t["status"] == "blocked"]
    if blocked:
        lines.append(f"blocked (needs you or the {R.top_role(cfg)}):")
        for t in blocked:
            lines.append(f"  {K(t['id'])} {t['title'][:70]}")
            q = blocked_question(t)
            if q:
                lines.append(f"      ? {q[:160]}{'…' if len(q) > 160 else ''}")
            lines.append(f'      ak answer {K(t["id"])} "<your answer>"   (or talk to its chat: ak attach {K(t["id"])})')
    review = [t for t in ts if t["status"] == "review"]
    if review:
        lines.append("review (finished, waiting to be checked):")
        lines += [f"  {K(t['id'])} {t['title'][:70]}   ak review {K(t['id'])}" for t in review]
    head = []
    need = needs.line(ts, project=key)
    if need:
        head.append(need)
    if stop.is_paused(root):
        head.append("PAUSED: nothing new starts until `ak resume`")
    lines[1:1] = head
    from agentrykit.toolgrant import pending
    asks = pending(ts)
    if asks:
        first = next(t["id"] for t in ts if t.get("tool_request"))
        lines += [f"tool requests (ak tools grant {first}, or ak tools deny {first}):"] + asks
    return "\n".join(lines)


def _bar_cmd(a) -> int | None:
    """The cockpit frame's own actions (cockpitbar); None = not one of them."""
    x = list(getattr(a, "args", None) or [])
    if a.action == "tick":
        CB.background()
        CB.tick(x[0] if x else L.tmux("display-message", "-p", "#{session_name}", check=False).strip())
        return 0
    if a.action == "keys":
        root = B.project_root()
        print(CB.KEYS_TEXT.format(top=R.top_role(B.kit_config(root))))
        if "--wait" in x:           # the menu's "Keys and help" pop-up stays until a key
            try:
                input("\nPress Enter to close.")
            except (EOFError, KeyboardInterrupt):
                pass
        return 0
    if a.action == "rules":
        return CB.rules_popup(B.project_root())
    if a.action == "rename":
        return CB.rename_popup(B.project_root())
    if a.action == "menu":
        return CB.show_menu(*(x + ["", "", ""])[:3])        # client, pane, submenu (goto, wake, move)
    if a.action == "idle":
        return CB.idle_pane(x[0] if x else "role")
    if a.action == "apex":                                  # Home's add / rename popups (agentrykit.apex)
        from agentrykit import apex
        return apex.prompt(*(x + [""])[:2]) if x and x[0] in ("add", "rename") else 2
    if a.action in ("task", "inbox", "models", "pane"):
        root = B.project_root()
        cfg = B.kit_config(root)
        if a.action == "task":
            return CB.task_popup(root, cfg)
        if a.action == "inbox":
            return CB.inbox_popup(root, cfg)
        if a.action == "models":
            return CB.models_popup(root, cfg)
        return CB.pane_action(root, cfg, *x[:4]) if 2 <= len(x) <= 4 else 2   # pane act [client [force, or move: login]]
    return None


def _cmd(a) -> int:
    rc = _bar_cmd(a)
    if rc is not None:
        return rc
    root = B.project_root()
    cfg = B.kit_config(root)
    try:
        if a.action == "down":
            if L.has_session(cfg):
                L.kill_session(L.session_name(cfg))
                print(f"closed {L.session_name(cfg)}")
            else:
                print("cockpit is not running")
            return 0
        if a.action == "status":
            text = status(root, cfg)
            state = B.kit_state_dir(root)
            state.mkdir(parents=True, exist_ok=True)
            (state / "STATUS.md").write_text(text + "\n")
            print(text)
            return 0
        for line in up(root, cfg):
            print(line)
        if a.no_attach:
            return 0
        sess = L.session_name(cfg)
        if os.environ.get("TMUX"):
            L.tmux("switch-client", "-t", f"={sess}", check=False)
            return 0
        if not sys.stdin.isatty():   # a script or a chat: tmux would only say "open terminal failed"
            print(f"The cockpit runs in tmux session {sess}; open it from a terminal: tmux -u attach -t ={sess}")
            return 0
        os.execvp("tmux", L.attach_argv(f"={sess}"))
    except L.LaunchError as e:
        print(f"ak cockpit: {e}", file=sys.stderr)
        return 2
    return 0


def register(sub) -> None:
    p = sub.add_parser("cockpit", help="tmux session: the top chat, live board, one window per worker")
    p.add_argument("action", nargs="?", default="up",
                   choices=("up", "status", "down", "keys", "tick", "menu", "idle", "task", "inbox", "models", "pane", "apex",
                            "rules", "rename"))
    p.add_argument("args", nargs="*", help=argparse.SUPPRESS)
    p.add_argument("--no-attach", action="store_true")
    p.set_defaults(func=_cmd)
