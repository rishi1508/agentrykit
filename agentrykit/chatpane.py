"""A chat's tmux pane: find it, read it, stop its chat and resume the same chat in the same place.

Used by the cockpit menu, the watcher, the home ticker and logins.py. It never picks the login: the caller
passes the Claude config dir the chat runs on.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

from agentrykit import procfs

WAIT_OLD = 'i=0; while [ "$0" -gt 1 ] && kill -0 "$0" 2>/dev/null && [ $i -lt 60 ]; do sleep 0.5; i=$((i+1)); done; exec "$@"'
_FMT_KEYS = ("window", "pane", "pid", "dead", "cmd", "role", "ticket", "account")
RESTART_MESSAGE = ("Your chat was restarted from the cockpit menu: this is your same chat, resumed. "
                   "Read your handover or notes file and the channel since your last post, then carry on.")


def pane_account(pid: str) -> str:
    try:
        env = procfs.read(int(pid), "environ").split(b"\0")
    except (OSError, ValueError):
        return ""
    for kv in env:
        if kv.startswith(b"CLAUDE_CONFIG_DIR="):
            return kv.split(b"=", 1)[1].decode("utf-8", "replace")
    return ""


def chat_panes(cfg: dict) -> dict[str, list[dict]] | None:
    """role -> its own-chat panes in the cockpit ({pane, pid, dead, account}); None when there is no cockpit
    (then the keeper starts nothing: a stopped team stays stopped)."""
    import shutil
    from agentrykit import launch as L
    if not shutil.which("tmux") or not L.has_session(cfg):
        return None
    fmt = L.SEP.join(["#{window_name}", "#{pane_id}", "#{pane_pid}", "#{pane_dead}", "#{pane_start_command}",
                      "#{" + L.OPT_ROLE + "}", "#{" + L.OPT_TICKET + "}", "#{" + L.OPT_ACCOUNT + "}"])
    out = L.tmux("list-panes", "-s", "-t", f"={L.session_name(cfg)}", "-F", fmt, check=False)
    res: dict[str, list[dict]] = {}
    for line in out.splitlines():
        f = dict(zip(_FMT_KEYS, line.split(L.SEP)))
        if len(f) != len(_FMT_KEYS) or f["ticket"] or "board list" in f["cmd"]:
            continue
        role = f["role"] or (f["window"] if f"agentrykit launch {f['window']}" in f["cmd"] else "")
        if not role:
            continue
        live = f["dead"] != "1"
        res.setdefault(role, []).append({"pane": f["pane"], "pid": f["pid"], "dead": not live,
                                         "account": f["account"] or (pane_account(f["pid"]) if live else "")})
    return res


def worker_panes(cfg: dict) -> list[dict]:
    """The cockpit's worker panes (a ticket's chat): [{pane, pid, dead, account, ticket, role}]."""
    import shutil
    from agentrykit import launch as L
    if not shutil.which("tmux") or not L.has_session(cfg):
        return []
    fmt = L.SEP.join(["#{window_name}", "#{pane_id}", "#{pane_pid}", "#{pane_dead}", "#{pane_start_command}",
                      "#{" + L.OPT_ROLE + "}", "#{" + L.OPT_TICKET + "}", "#{" + L.OPT_ACCOUNT + "}"])
    out = []
    for line in L.tmux("list-panes", "-s", "-t", f"={L.session_name(cfg)}", "-F", fmt, check=False).splitlines():
        f = dict(zip(_FMT_KEYS, line.split(L.SEP)))
        if len(f) != len(_FMT_KEYS) or not f["ticket"]:
            continue
        live = f["dead"] != "1"
        out.append({"pane": f["pane"], "pid": f["pid"], "dead": not live, "ticket": f["ticket"], "role": f["role"],
                    "account": f["account"] or (pane_account(f["pid"]) if live else "")})
    return out


def home_pane() -> dict | None:
    """{pane, pid, dead, cmd} of Home's main chat: the `launch main` pane of the agentrykit-home session."""
    import shutil
    from agentrykit import home as H
    from agentrykit import launch as L
    if not shutil.which("tmux") or not H.has_session():
        return None
    fmt = L.SEP.join(["#{pane_id}", "#{pane_pid}", "#{pane_dead}", "#{pane_start_command}"])
    out = L.tmux("list-panes", "-s", "-t", f"={H.SESSION}", "-F", fmt, check=False)
    for ln in out.splitlines():
        f = ln.split(L.SEP)
        if len(f) == 4 and "launch main" in f[3]:
            return {"pane": f[0], "pid": f[1], "dead": f[2] == "1", "cmd": f[3]}
    return None


def capture(pane: str) -> str:
    from agentrykit import launch as L
    return L.tmux("capture-pane", "-p", "-t", pane, check=False)


def _top_name(root: Path, cfg: dict, role: str) -> str:
    from agentrykit import roles as R
    return R.top_chat_name(cfg, root.name) if role == R.top_role(cfg) else ""


def start_chat(root: Path, cfg: dict, state: Path, role: str, account: str, message: str,
               ps: list[dict] | None = None) -> str:
    """(Re)start a role's own chat on `account` with `message`, resuming its chat. The role's pane is reused (its
    old chat is stopped first; the new one waits until the old process is gone, so the chat is never open
    twice); any other pane of the role is closed. Returns the pane id."""
    from agentrykit import launch as L
    d = Path(state) / "chat-start"
    d.mkdir(parents=True, exist_ok=True)
    packet = d / f"{role}.message.md"
    packet.write_text(message + "\n")
    ps = list(ps or [])
    target = next((p for p in ps if not p["dead"]), None) or (ps[0] if ps else None)
    name = _top_name(root, cfg, role)
    for p in ps:
        if p is not target or L.strict_tier():
            L.tmux("kill-pane", "-t", p["pane"], check=False)
    if target is None and name and not L.strict_tier():   # the top chat comes back in its own tab
        from agentrykit import cockpit as CK
        if CK.repair_top(root, cfg, account=account, message_file=str(packet)):
            return next((x["pane_id"] for x in CK._panes(L.session_name(cfg))
                         if CK.is_top_chat(x, role) and x["pane_dead"] != "1"), "")
    if target is None or L.strict_tier():
        return L.start_in_cockpit(root, cfg, role, account=account, name=name, packet=packet)
    refused = L.owner_pane_refusal(L._config_dir(account))
    if refused:
        raise L.LaunchError(refused)
    L.build_command(root, cfg, state, role, account=account, name=name, cwd=root)  # config errors surface here
    old = target["pid"] if not target["dead"] and str(target["pid"]).isdigit() else "0"
    from agentrykit import share
    live = share.live_chat(state, cfg, role)
    if live:     # the chat is open: fine when it is THIS pane's own chat (it is the one being replaced), else refuse
        if old == "0" or not in_tree(live[0], int(old)):
            raise L.LaunchError(f"this chat is already open in process {live[0]} on {live[1]}, outside its pane; "
                                "close it first")
        old = str(live[0])
        # keep the pane open when the chat exits (else tmux closes it and there is nothing to respawn in place)
        L.tmux("set-option", "-p", "-t", target["pane"], "remain-on-exit", "on", check=False)
        stop(live[0])
    cmd = [sys.executable, "-m", "agentrykit", "launch", role, "--here", "--account", account,
           "--message-file", str(packet)] + (["--name", name] if name else [])
    L.tmux("respawn-pane", "-k", "-t", target["pane"], "-c", str(root), *L.window_env(root, state, account),
           "sh", "-c", WAIT_OLD, old, *cmd)
    if live:
        L.tmux("set-option", "-p", "-u", "-t", target["pane"], "remain-on-exit", check=False)
    for opt, v in ((L.OPT_ROLE, role), (L.OPT_ACCOUNT, account), (L.OPT_NAME, name), (L.OPT_ROOT, str(root))):
        if v:
            L.tmux("set-option", "-p", "-t", target["pane"], opt, v, check=False)
    pid = L.tmux("display-message", "-p", "-t", target["pane"], "#{pane_pid}", check=False).strip()
    if pid:
        L.tmux("set-option", "-p", "-t", target["pane"], L.OPT_PID, pid, check=False)
    return target["pane"]


def _ppid(pid: int) -> int:
    try:
        return int(procfs.text(pid, "stat").rsplit(")", 1)[1].split()[1])
    except (OSError, ValueError, IndexError):
        return 0


def in_tree(pid: int, top: int) -> bool:
    """Is `pid` the pane's process `top` or one of its descendants?"""
    for _ in range(64):
        if pid == top:
            return True
        if pid <= 1:
            return False
        pid = _ppid(pid)
    return False


def stop(pid: int, wait: float = 10.0) -> bool:
    """Stop one chat cleanly by its own pid (SIGTERM lets it save its history), waiting up to `wait` s for it to
    exit. The pane's respawn (-k) and the new chat's wait for the old pid cover a chat that takes longer."""
    import signal
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return True
    end = time.time() + wait
    while time.time() < end:
        try:
            os.kill(pid, 0)
        except OSError:
            return True
        if _proc_zombie(pid):
            return True
        time.sleep(0.2)
    return False


def _proc_zombie(pid: int) -> bool:
    try:
        return procfs.text(pid, "stat").rsplit(")", 1)[1].split()[0] == "Z"
    except (OSError, IndexError):
        return False


def restart_pane(root: Path, cfg: dict, state: Path, pane: str, role: str = "",
                 fallback=lambda role: "") -> tuple[str, str]:
    """The cockpit menu's "Restart this chat": stop the pane's own chat by its pid, wait for it to exit and
    resume the same chat in the same pane, on the login it runs on (else `fallback(role)`).
    Returns (the role, what to say)."""
    from agentrykit import launch as L
    fmt = L.SEP.join(["#{pane_pid}", "#{pane_dead}", "#{" + L.OPT_ROLE + "}", "#{" + L.OPT_ACCOUNT + "}",
                      "#{" + L.OPT_NAME + "}"])
    parts = L.tmux("display-message", "-p", "-t", pane, fmt, check=False).strip().split(L.SEP)
    if len(parts) != 5 or not (parts[2] or role):
        raise L.LaunchError(f"{pane} is not a chat pane")
    pid, dead, own, account, name = parts
    role = own or role
    account = account or (pane_account(pid) if dead != "1" else "") or fallback(role)
    if not account:
        raise L.LaunchError(f"can't tell the Claude config dir the {role} chat runs on")
    start_chat(root, cfg, state, role, account, RESTART_MESSAGE,
               [{"pane": pane, "pid": pid, "dead": dead == "1", "account": account}])
    return role, f"{name or role.capitalize()}: restarted in place (same chat, {account})"


# ---------------------------------------------------------------- Home's main chat

def _home_cmd(account: str, message: str) -> tuple[list[str], list[str]]:
    """(tmux -e env, the command) that starts Home's main chat on `account` with `message`, resuming its chat."""
    from agentrykit import home as H
    home = H.home_dir()
    packet = home / "restart.message.md"
    packet.parent.mkdir(parents=True, exist_ok=True)
    packet.write_text(message + "\n")
    env = H._env()
    env = [x for i, x in enumerate(env) if not (x.startswith("CLAUDE_CONFIG_DIR=") or
                                                 (x == "-e" and i + 1 < len(env) and env[i + 1].startswith("CLAUDE_CONFIG_DIR=")))]
    env += ["-e", f"CLAUDE_CONFIG_DIR={os.path.normpath(os.path.expanduser(account))}"]
    return env, [sys.executable, "-m", "agentrykit", "launch", "main", "--here", "--message-file", str(packet)]


def start_home(account: str, message: str) -> None:
    """Home's main chat exited and its pane closed with it: put it back on the left of the main window (or a
    new main window first), same chat resumed on `account`."""
    from agentrykit import home as H
    from agentrykit import launch as L
    env, cmd = _home_cmd(account, message)
    names = L.tmux("list-windows", "-t", f"={H.SESSION}", "-F", "#{window_name}", check=False).split()
    if "main" in names:
        L.tmux("split-window", "-d", "-h", "-b", "-l", "55%", "-t", f"={H.SESSION}:main", "-c", str(H.home_dir()),
               *env, *cmd)
    else:
        L.tmux("new-window", "-d", "-b", "-t", f"={H.SESSION}:^", "-n", "main", "-c", str(H.home_dir()), *env, *cmd)


HOME_GONE = ("You are the owner's main assistant (Home). Your chat had exited, so the home ticker started it "
                "again on {to}. This is your same chat, resumed. Read your notes, then carry on.")


def follow_home(pane: dict | None) -> str:
    """Claude Code can move a running chat to a new session id (a fork, /clear). Record the one Home's process has
    open now: a restart with the old id would bring back a chat without everything said since. Returns the new id
    when it changed, else ""."""
    from agentrykit import home as H
    from agentrykit import profile as P
    from agentrykit import share, util
    if not pane or pane["dead"] or not str(pane["pid"]).isdigit():
        return ""
    home = H.home_dir()
    sid, dirs, _ = share._chat_dirs(home, P.load(), "main", "", dict(os.environ))
    for d in dict.fromkeys(dirs):
        try:
            now = str(json.loads((Path(d) / "sessions" / f"{pane['pid']}.json").read_text())["sessionId"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if now == sid or not share.transcript(d, home, now).is_file():
            return ""
        util.atomic_write(share.chat_file(home, "main"), now + "\n")
        return now
    return ""


def restart_home(pane: dict, account: str, message: str) -> None:
    """Resume Home's main chat in its own pane on `account`: the old chat is stopped first and the new one waits
    for it to exit, so the chat is never open twice (`launch main` resumes the same session id: launch.build_home_command)."""
    from agentrykit import home as H
    from agentrykit import launch as L
    from agentrykit import profile as P
    from agentrykit import share
    home = H.home_dir()
    follow_home(pane)
    env, cmd = _home_cmd(account, message)
    old = pane["pid"] if not pane["dead"] and str(pane["pid"]).isdigit() else "0"
    live = share.live_chat(home, P.load(), "main")
    if live:
        old = str(live[0]) if old == "0" or in_tree(live[0], int(old)) else old
        L.tmux("set-option", "-p", "-t", pane["pane"], "remain-on-exit", "on", check=False)
        stop(live[0])
    L.tmux("respawn-pane", "-k", "-t", pane["pane"], "-c", str(home), *env, "sh", "-c", WAIT_OLD, old, *cmd)
    if live:
        L.tmux("set-option", "-p", "-u", "-t", pane["pane"], "remain-on-exit", check=False)
