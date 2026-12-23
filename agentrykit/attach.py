"""`ak attach T-n`: talk to a worker.

- cockpit worker: opens its tmux window (switch-client inside tmux, else attach to the session there);
- headless worker that is running: follows its output here (Ctrl-C stops following, not the worker);
- headless worker that has ended (it asked a question and stopped): reopens its chat here with
  `claude --resume <session>`, same account, flags and worktree, so you answer it directly;
- anything else: says where the ticket is and how to answer it (`ak answer T-n "..."`; on a terminal it asks for the answer right there).
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

from agentrykit import board as B
from agentrykit import cockpit as C
from agentrykit import headless as H
from agentrykit import launch as L


def find_worker(cfg: dict, tid: str) -> dict | None:
    return next((w for w in L.running_workers(cfg) if w.get("ticket") == tid), None)


def open_pane(cfg: dict, pane: str, inside_tmux: bool, execvp=os.execvp) -> int:
    L.tmux("select-window", "-t", pane, check=False)
    L.tmux("select-pane", "-t", pane, check=False)
    if inside_tmux:
        L.tmux("switch-client", "-t", pane)
        return 0
    execvp("tmux", L.attach_argv(f"={L.session_name(cfg)}"))
    return 0


def follow(log: Path, pid: str, out=None, poll: float = 1.0, alive=H.alive, max_idle: int | None = None) -> int:
    """Print the worker's log readably from the start, then new lines until it ends or Ctrl-C."""
    out = out or sys.stdout
    idle = 0
    try:
        with open(log, encoding="utf-8", errors="replace") as fh:
            while True:
                line = fh.readline()
                if line:
                    idle = 0
                    text = H.render(line)
                    if text:
                        out.write(text + "\n")
                        out.flush()
                    continue
                if not alive(pid):
                    out.write("· the worker has ended\n")
                    return 0
                idle += 1
                if max_idle is not None and idle > max_idle:
                    return 0
                time.sleep(poll)
    except KeyboardInterrupt:
        out.write("\n(stopped following; the worker keeps running)\n")
        return 0
    except OSError as e:
        print(f"ak attach: cannot read {log}: {e}", file=sys.stderr)
        return 2


def resume(root: Path, cfg: dict, t: dict, rec: dict, sid: str, execvpe=os.execvpe) -> int:
    """Reopen a finished headless worker's chat interactively in this terminal."""
    state = B.kit_state_dir(root)
    cwd = Path(rec.get("cwd") or root)
    argv, env = L.build_command(root, cfg, state, t["role"], ticket=t["id"], account=rec.get("account", ""),
                                name=rec.get("name", ""), message="-", cwd=cwd)
    argv = argv[:-1] + ["--resume", sid]          # the run's own conversation, not a new first message
    env["AGENTRYKIT_HEADLESS"] = "1"
    env["PYTHONPATH"] = L._kit_pythonpath()
    # this process becomes the chat (exec keeps the pid), so `ak retire` from it finds the run record
    H.write_record(state, {**rec, "pid": os.getpid(), "started": B.now(), "resumed": sid})
    board = B.Board(state)
    with board.lock():                            # dispatch must see this chat as the ticket's live worker
        cur = board.get(t["id"])
        cur.setdefault("claim", {})["pane"] = H.PANE_PREFIX + str(os.getpid())
        board._write(cur)
    os.chdir(cwd)
    execvpe("claude", argv, env)
    return 0


def attach(root: Path, cfg: dict, tid: str, *, inside_tmux: bool | None = None, execvp=os.execvp,
           execvpe=os.execvpe, follower=follow) -> int:
    board = B.board_for(root)
    try:
        t = board.get(tid)
    except B.BoardError as e:
        print(f"ak attach: {e}", file=sys.stderr)
        return 2
    tid = t["id"]                     # stored T-n, whichever spelling was typed (KEY-n, T-n, n)
    state = B.kit_state_dir(root)
    w = find_worker(cfg, tid)
    rec = H.read_record(state, tid)
    if w and not w.get("headless"):
        return open_pane(cfg, w["pane"], bool(os.environ.get("TMUX")) if inside_tmux is None else inside_tmux,
                         execvp)
    if w:
        print(f"{B.shown(tid, board.key)} is running headless; its output follows (Ctrl-C stops following, not the worker).")
        return follower(Path(rec["log"]), w["pid"])
    q = C.blocked_question(t) if t["status"] == "blocked" else ""
    print(f"{B.shown(tid, board.key)} [{t['status']}] {t['title']}" + (f"\n  ? {q}" if q else ""))
    sid = H.session_id(Path(rec["log"])) if rec and rec.get("log") else ""
    if sid and t["status"] in ("blocked", "in-progress", "review"):
        print("Reopening its chat here; answer it, and it carries on. Leave with /exit.")
        sys.stdout.flush()
        return resume(root, cfg, t, rec, sid, execvpe)
    if t["status"] == "blocked":
        from agentrykit import answer
        if sys.stdin.isatty() and not answer.is_agent():
            return answer.answer(root, t["id"], "")
        print(f'No chat is running for {t["id"]}. Answer it and it goes back to work: '
              f'ak answer {t["id"]} "<your answer>"')
        return 1
    print(f"No chat is running for {B.shown(tid, board.key)}.")
    return 1


def _cmd(a) -> int:
    root = B.project_root()
    cfg = B.kit_config(root)
    try:
        return attach(root, cfg, a.ticket)
    except L.LaunchError as e:
        print(f"ak attach: {e}", file=sys.stderr)
        return 2


def register(sub) -> None:
    p = sub.add_parser("attach", help="talk to a worker: open its window, or follow / reopen its headless chat")
    p.add_argument("ticket", help="the ticket id, e.g. T-3")
    p.set_defaults(func=_cmd)
