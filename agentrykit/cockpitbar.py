"""The cockpit's frame: top bar, one tab per role, the Alt+m menu and the keys.

    ak cockpit tick <session>          what the bar runs every 15 s: tab marks, tab order, idle role tabs, keys
                                       (at nice 10; tmux also runs it on a redraw, at most once per 5 s)
    ak cockpit menu <client> <pane>    the Alt+m menu (also: click the project name or "☰ Menu", right-click a chat)
    ak cockpit keys                    the keyboard shortcuts

Tabs: home (the top chat + the board), status, then one per role. A role's chats open as panes in its tab, side by
side; a role with nothing running keeps its tab with a one-line idle pane (grey tab). Marks after a role's name:
● a chat of it is working now, ○ open but idle; orange = running, grey = nothing running. Running roles sort left,
but a tab someone is looking at never moves.

Keys are server-wide in tmux, so ours act only in a kit session (`agentrykit-*`): a key the user already bound
(in ~/.tmux.conf) keeps doing exactly that everywhere else.
"""
from __future__ import annotations

import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

from agentrykit import procfs

HOME_TAB = "home"
STATUS_TAB = "status"
OPT_IDLE = "@ak_idle"        # pane option: this pane only holds an empty role tab open
OPT_ROLES = "@ak_roles"      # session option: the role tabs, in order
OPT_ROOT = "@ak_root"        # session option: the project folder (to reopen a role tab)
OPT_LABEL = "@ak_label"      # session option: the project name, as the menu title
SEP = "|;|"
IN_KIT = "#{m:agentrykit-*,#{session_name}}"
MARK = "agentrykit cockpit"  # in every command we bind: how a re-run knows a key is already ours

# The bar: the project name in capitals, orange, on the left (click = menu);
# only "☰ Menu" and the clock on the right (24 columns), so the role tabs always fit. Tab marks in the tab names.
# The key hints live in the menu ("Keys and help…"), never on the bar: at 134 columns they squeezed the tabs.
STYLE = "bg=#1f1f1f,fg=#d0d0d0"
TAB_FMT = ("#{?#{==:#{@live},0},#[fg=colour242] #W ,#{?#{==:#{@live},3},#[fg=colour242] #W #{@cue}#[default] ,"
           "#[fg=colour208#,bold] #W #{@cue}#[default] }}")
TAB_CUR_FMT = ("#{?#{||:#{==:#{@live},0},#{==:#{@live},3}},#[bg=colour242#,fg=colour16#,bold] #W #{@cueplain} ,"
               "#[bg=colour208#,fg=colour16#,bold] #W #{@cueplain} }")
BORDER_FMT = " #{pane_title} "
BELL_STYLE = "bg=#b91c1c,fg=#ffffff,bold"   # a chat that rang the bell shows red
RIGHT_LEN = 24              # the reference status-right-length: " ☰ Menu " + " HH:MM " and room to spare
LOOK = "2"                   # @ak_look: bump when the tab formats change, so open cockpits pick them up

INTERVAL = "15"              # status-interval: the tick's own pace (at 5 s, ~1 core with the Status tab)
TICK_MIN_GAP = 5.0           # tmux also runs #() on a redraw (window switch, a bell): at most this often
TICK_NICE = 10

WORKING = re.compile(r"esc to interrupt|… \([0-9]+(h|m|s)|^\s*◯ .* [0-9]+[hms]( [0-9]+[ms])? · ", re.M)


def tmux(*args: str, check: bool = False) -> str:
    from agentrykit import launch as L
    return L.tmux(*args, check=check)


def background(level: int = 10) -> None:
    """Run this process at nice `level` or lower priority: the bar tick and the status tab are cosmetic and must
    not take CPU from real work (a project's test gates at nice 19 starved behind them)."""
    try:
        cur = os.nice(0)
        if cur < level:
            os.nice(level - cur)
    except OSError:
        pass


_MARK = "@@ak-opt-end@@"


def sync_win_opts(wid: str, want: dict[str, str | None]) -> None:
    """Make window `wid`'s own options match `want` (None = unset) in two tmux calls, not two per option: the
    bar tick runs every 5 s for every tab, and one process per option was most of its CPU."""
    names = list(want)
    if not wid or not names:
        return
    read: list[str] = []
    for opt in names:
        read += ["show-options", "-wqv", "-t", wid, opt, ";", "display-message", "-p", _MARK, ";"]
    parts = tmux(*read[:-1]).split(_MARK + "\n")
    if len(parts) != len(names) + 1:   # something odd in a value: one call per option, as before
        parts = [tmux("show-options", "-wqv", "-t", wid, o) for o in names] + [""]
    write: list[str] = []
    for opt, have in zip(names, parts):
        v = want[opt]
        if v is None:
            if have.strip():
                write += ["set-option", "-wu", "-t", wid, opt, ";"]
        elif have.rstrip("\n") != v:
            if v.endswith(";"):   # tmux would read a trailing ; as a separator: set it on its own
                tmux("set-option", "-w", "-t", wid, opt, v)
            else:
                write += ["set-option", "-w", "-t", wid, opt, v, ";"]
    if write:
        tmux(*write[:-1])


def kit_cmd(*args: str) -> str:
    """A shell command line that runs `python -m agentrykit <args>` from tmux (no PYTHONPATH there)."""
    from agentrykit import launch as L
    py = f"PYTHONPATH={shlex.quote(L._kit_pythonpath())} {shlex.quote(sys.executable)} -m agentrykit"
    return " ".join([py, *args])


def bar_label(label: str) -> str:
    """The name on the bar, in capitals (" ACME ☰ ")."""
    return label.upper()


def left(label: str) -> str:
    return f"#[bg=#f97316,fg=#000000,bold] {bar_label(label)} ☰ #[default] "


def left_len(label: str) -> int:
    """len(name) + 7: the name, the two spaces, ☰, the space after it and one spare (12 for a 5-letter name)."""
    return len(label) + 7


def right() -> str:
    tick = kit_cmd("cockpit", "tick", "'#{session_name}'")     # formats inside #() are expanded first
    return f"#({tick})#[bg=#3a3a3a,fg=#ffffff,bold] ☰ Menu #[default] #[fg=#d0d0d0]%H:%M "


def session_options(label: str) -> list[tuple[str, str]]:
    """The bar, set on the kit session itself (the user's global options stay as they are)."""
    return [("status", "on"), ("status-position", "top"), ("status-interval", INTERVAL), ("status-style", STYLE),
            ("status-justify", "left"),
            ("status-left", left(label)), ("status-left-length", str(left_len(label))),
            ("status-right", right()), ("status-right-length", str(RIGHT_LEN)),
            ("set-titles", "on"), ("set-titles-string", f"{label} · #W"), (OPT_LABEL, label)]


def tab_look(window: str) -> None:
    """Tab colours and marks: window options, so set on each window (only once: a marker says it is done)."""
    if tmux("show-options", "-wqv", "-t", window, "@ak_look").strip() == LOOK:
        return
    for opt, v in (("window-status-format", TAB_FMT), ("window-status-current-format", TAB_CUR_FMT),
                   ("window-status-separator", " "), ("window-status-activity-style", "default"),
                   ("window-status-bell-style", BELL_STYLE),
                   # pane titles on the top border ("── Your tasks ──"), the active pane's border orange
                   ("pane-border-status", "top"), ("pane-border-format", BORDER_FMT),
                   ("pane-active-border-style", "fg=#f97316"), ("pane-border-lines", "single"),
                   ("automatic-rename", "off"), ("allow-rename", "off"), ("@ak_look", LOOK)):
        tmux("set-option", "-w", "-t", window, opt, v)


# ------------------------------------------------------------------ keys
def _ours() -> dict[str, str]:
    menu = f"run-shell -b \"{kit_cmd('cockpit', 'menu', chr(39) + '#{client_name}' + chr(39), chr(39) + '#{pane_id}' + chr(39))}\""
    keys = {f"M-{i}": f"select-window -t :{i}" for i in range(1, 10)}
    keys.update({"M-[": "previous-window", "M-]": "next-window",
                 "M-Left": "select-pane -L", "M-Right": "select-pane -R", "M-Up": "select-pane -U",
                 "M-Down": "select-pane -D", "M-Enter": "resize-pane -Z",
                 "M-h": f"select-window -t :{HOME_TAB}", "M-s": f"select-window -t :{STATUS_TAB}",
                 "M-q": "detach-client", "M-m": menu,
                 # menus open on button RELEASE (on press, tmux 3.4 closes the menu on that same release)
                 "MouseUp1StatusLeft": menu, "MouseUp1StatusRight": menu,
                 "MouseDown3Pane": "select-pane -t =", "MouseUp3Pane": "select-pane -t = ; " + menu})
    # Ctrl+Z on a chat: a cockpit pane has no shell to `fg` it, so Claude Code's suspend would leave the chat on
    # its "suspended" screen for ever. On a chat it only says so; on anything else C-z goes through.
    keys["C-z"] = ('if-shell -F "#{m:*claude*,#{pane_current_command}}" '
                   '"display-message \'Ctrl+Z is off for chats here (Ctrl+_ undoes typing)\'" "send-keys C-z"')
    # The wheel over a pane that draws a live view (board, task box, Home panels: they set @ak_view on their own
    # pane) goes to the program as mouse keys, or nowhere, and never opens copy-mode, which froze the last frame
    #. Chats keep tmux's own wheel (copy-mode to read back). Wheel-down never opens copy-mode.
    keys["WheelUpPane"] = ('if-shell -F "#{@ak_view}" '
                           '{ if-shell -F "#{||:#{pane_in_mode},#{mouse_any_flag}}" { send-keys -M } } '
                           f'{{ {WHEEL_UP_DEFAULT} }}')
    return keys


WHEEL_UP_DEFAULT = 'if-shell -F "#{||:#{pane_in_mode},#{mouse_any_flag}}" { send-keys -M } { copy-mode -e }'  # tmux's
DEFAULTS = {"WheelUpPane": WHEEL_UP_DEFAULT}


_BIND = re.compile(r"^bind-key\s+(?:-r\s+)?(?:-N\s+\"(?:[^\"\\]|\\.)*\"\s+)?-T\s+root\s+(\S+)\s+(.*)$")


def theirs(key: str) -> str | None:
    """What `key` does now outside our sessions: the user's own binding, or None."""
    for line in tmux("list-keys", "-T", "root", key).splitlines():
        m = _BIND.match(line.strip())
        if m and m.group(1) == key:
            return m.group(2).strip()
    return None


def _orig_opt(key: str) -> str:
    return "@ak_key_" + key.encode().hex()       # where the user's own binding of `key` is kept


def _peel(cmd: str) -> str | None:
    """The user's own command inside a binding of ours. A re-run once took every key but M-m for the user's
    and nested it one level deeper each time (25 KB per key after weeks): unwrap down to what is not ours."""
    while cmd and IN_KIT in cmd:
        try:
            parts = shlex.split(cmd)
        except ValueError:
            return None
        cmd = parts[4] if len(parts) > 4 and parts[:3] == ["if-shell", "-F", IN_KIT] else None
    return cmd or None


def bind_keys() -> int:
    """Bind our keys for kit sessions, keeping whatever the user bound for every other session (kept in a global
    option the first time, so a re-run or a reloaded ~/.tmux.conf never loses it). Returns how many it bound."""
    n = 0
    for key, ours in _ours().items():
        cur = theirs(key)
        if cur and (MARK in cur or IN_KIT in cur):
            cur = _peel(tmux("show-options", "-gqv", _orig_opt(key)).strip())
        tmux("set-option", "-g", _orig_opt(key), cur or "")
        other = cur or DEFAULTS.get(key) or ("" if key.startswith("Mouse") else f"send-keys {key}")
        tmux("bind-key", "-n", key, "if-shell", "-F", IN_KIT, ours, *([other] if other else []))
        n += 1
    return n


def keys_ok() -> bool:
    cur = theirs("M-m") or ""
    return MARK in cur


KEYS_TEXT = f"""No prefix needed:
  Alt+1 home (the {{top}} + your tasks) · Alt+2 status · Alt+3… role tabs
  Alt+← → ↑ ↓   move between the chats of a role       Alt+Enter  full-screen a chat / back
  Alt+[  Alt+]  previous / next tab                    Alt+q      leave (everything keeps running)
  Alt+m         the menu (or click "☰ Menu" / the project name, or right-click a chat)
Mouse: click to focus, scroll to read back, drag borders to resize.
Tabs: orange = its chats are running, grey = none; ● working now, ○ open but idle."""


# ------------------------------------------------------------------ role tabs
def idle_command(role: str) -> list[str]:
    return [sys.executable, "-m", "agentrykit", "cockpit", "idle", role]


def _pane_env(root: str) -> list[str]:
    from agentrykit import launch as L
    env = {"PYTHONPATH": L._kit_pythonpath(), "AGENTRYKIT_ROOT": root, **L.utf8_env()}
    return [x for k, v in env.items() for x in ("-e", f"{k}={v}")]


def open_role_tab(session: str, role: str, root: str) -> str:
    """An empty role tab: one idle pane. Returns the window id."""
    out = tmux("new-window", "-d", "-t", f"={session}:", "-n", role, "-c", root, "-P", "-F",
               "#{window_id}" + SEP + "#{pane_id}", *_pane_env(root), *idle_command(role)).strip()
    wid, _, pane = out.partition(SEP)
    if pane:
        tmux("set-option", "-p", "-t", pane, OPT_IDLE, "1")
        tmux("select-pane", "-t", pane, "-T", role)
    if wid:
        tab_look(wid)
    return wid


def ensure_role_tabs(session: str, roles: list[str], root: str) -> list[str]:
    """One tab per role (in order), each opened idle when missing. Remembers the list on the session."""
    tmux("set-option", "-t", f"={session}:", OPT_ROLES, " ".join(roles))
    tmux("set-option", "-t", f"={session}:", OPT_ROOT, root)
    have = set(tmux("list-windows", "-t", f"={session}", "-F", "#{window_name}").split())
    made = [r for r in roles if r not in have]
    for r in made:
        open_role_tab(session, r, root)
    for w in tmux("list-windows", "-t", f"={session}", "-F", "#{window_id}").split():
        tab_look(w)
    return made


def place_pane(session: str, role: str, cwd: str, args: list[str]) -> str:
    """Open a chat of `role` as a pane in the role's tab (beside its other chats); the idle pane goes. A tab with
    no room left (a small terminal) gets a second tab of the same name. Returns the pane id."""
    rows = tmux("list-panes", "-s", "-t", f"={session}", "-F",
                SEP.join(["#{window_id}", "#{window_name}", "#{pane_id}", "#{" + OPT_IDLE + "}",
                          "#{@ak_ticket}"])).splitlines()
    wins = [r.split(SEP) for r in rows]
    wid = next((f[0] for f in wins if len(f) >= 4 and f[1] == role), "")
    pane = ""
    if wid:
        side = ["-h", "-b", "-l", "60%"] if role == HOME_TAB else []     # home: the chat left of the board
        pane = tmux("split-window", "-d", *side, "-t", wid, "-c", cwd, "-P", "-F", "#{pane_id}", *args).strip()
    if not pane:
        pane = tmux("new-window", "-d", "-t", f"={session}:", "-n", role, "-c", cwd, "-P", "-F", "#{pane_id}",
                    *args, check=True).strip()
        wid = tmux("display-message", "-p", "-t", pane, "#{window_id}").strip()
    else:
        for f in wins:
            ticket = f[4] if len(f) > 4 else ""
            if len(f) >= 4 and f[0] == wid and f[3] == "1" and not ticket:   # a ticket's chat is never idle
                tmux("kill-pane", "-t", f[2])
        if role != HOME_TAB:
            tmux("select-layout", "-t", wid, "tiled")
    if wid:
        tab_look(wid)
    return pane


# ------------------------------------------------------------------ the tick (bar runs it every 15 s)
def _cue(panes: list[dict], capture, lost: set[str] = frozenset()) -> tuple[int, str, str]:
    """(@live, @cue, @cueplain) for a role tab: 2 = working (●), 1 = open (○), 3 = every chat
    it had runs on a Claude login the project no longer allows (✕ red), 0 = nothing."""
    live = [p for p in panes if p["idle"] != "1" and p["dead"] != "1"]
    down = [p for p in live if p.get("account") and p["account"] in lost]
    live = [p for p in live if p not in down]
    if not live:
        return (3, "#[fg=colour160]✕", "✕") if down else (0, "", "")
    if any(WORKING.search("\n".join([x for x in capture(p["pane"]).splitlines() if x.strip()][-14:]))
           for p in live):
        return 2, "#[fg=colour46]●", "●"
    return 1, "#[fg=colour250]○", "○"


def _capture(pane: str) -> str:
    return tmux("capture-pane", "-p", "-t", pane)


def tick_due(session: str, now: float | None = None) -> bool:
    """May the tick for `session` run now? At most once per TICK_MIN_GAP s; True also stamps this run."""
    from agentrykit import util
    now = time.time() if now is None else now
    d = util.xdg_state_home() / util.APP / "_home" / "ticks"
    f = d / (re.sub(r"[^\w.-]", "_", session) or "_")
    try:
        if 0 <= now - f.stat().st_mtime < TICK_MIN_GAP:
            return False
    except OSError:
        pass
    try:
        d.mkdir(parents=True, exist_ok=True)
        f.touch()
        os.utime(f, (now, now))
    except OSError:
        pass
    return True


def tick(session: str, capture=_capture) -> None:
    from agentrykit import apex
    if tmux("show-options", "-qv", "-t", f"={session}:", "status-interval").strip() not in ("", INTERVAL):
        tmux("set-option", "-t", f"={session}:", "status-interval", INTERVAL)   # a cockpit an older kit opened
    if session == apex.SESSION:
        apex.tick(capture)
        if not keys_ok():
            bind_keys()
        return
    roles = tmux("show-options", "-qv", "-t", f"={session}:", OPT_ROLES).split()
    if not roles and not tmux("show-options", "-qv", "-t", f"={session}:", OPT_ROOT).strip():
        return
    root = tmux("show-options", "-qv", "-t", f"={session}:", OPT_ROOT).strip()
    from agentrykit import launch as L
    rows = tmux("list-panes", "-s", "-t", f"={session}", "-F",
                SEP.join(["#{window_id}", "#{window_name}", "#{window_index}", "#{pane_id}", "#{pane_dead}",
                          "#{" + OPT_IDLE + "}", "#{" + L.OPT_ACCOUNT + "}"])).splitlines()
    wins: dict[str, dict] = {}
    for r in rows:
        f = r.split(SEP)
        if len(f) != 7:
            continue
        w = wins.setdefault(f[0], {"id": f[0], "name": f[1], "index": int(f[2] or 0), "panes": []})
        w["panes"].append({"pane": f[3], "dead": f[4], "idle": f[5], "account": f[6]})
    lost = _not_allowed(root, {p["account"] for w in wins.values() for p in w["panes"] if p["account"]})
    if root and roles:
        names = {w["name"] for w in wins.values()}
        for r in roles:
            if r not in names:
                open_role_tab(session, r, root)
    live, idle = [], []
    for w in sorted(wins.values(), key=lambda w: w["index"]):
        if w["name"] in (HOME_TAB, STATUS_TAB) or w["index"] == min(x["index"] for x in wins.values()):
            # home and status are never marked: no @live means always orange, no cue dot
            sync_win_opts(w["id"], {"@live": None, "@cue": None, "@cueplain": None})
            continue
        n, cue, plain = _cue(w["panes"], capture, lost)
        sync_win_opts(w["id"], {"@live": str(n), "@cue": cue, "@cueplain": plain})
        (live if n else idle).append(w)
    _sort(session, wins, live, idle)
    if not keys_ok():
        bind_keys()


def _not_allowed(root: str, used: set[str]) -> set[str]:
    """The Claude config dirs chats run on that the project no longer allows. Read fresh each tick, so a config
    change shows at the next one."""
    if not used or not root:
        return set()
    try:
        from pathlib import Path
        from agentrykit import account as A
        from agentrykit import board as B
        cfg = B.kit_config(Path(root))
        if not A.configured(cfg):
            return set()
        ok = {A.norm(d) for d in A.allowed_dirs(cfg)}
        return {a for a in used if A.norm(a) not in ok}
    except Exception:
        return set()


def _sort(session: str, wins: dict, live: list[dict], idle: list[dict]) -> None:
    """home, status, the running roles, the rest; never moving a tab someone is looking at (tmux keeps the
    position, not the tab, so a swap there would change what they see)."""
    viewed = {ln.split(SEP)[1] for ln in tmux("list-clients", "-F", "#{session_name}" + SEP + "#{window_index}")
              .splitlines() if ln.split(SEP)[0] == session and SEP in ln}
    first = sorted(wins.values(), key=lambda w: w["index"])
    head = [w for w in first if w["name"] == HOME_TAB] or first[:1]
    head += [w for w in first if w["name"] == STATUS_TAB and w not in head]
    order = head + live + idle
    place(session, first, order, viewed)


def place(session: str, wins: list[dict], order: list[dict], viewed: set[str]) -> None:
    """Swap the tabs into `order`, from the indexes just listed (`wins`), keeping track of each swap itself
    rather than asking tmux for every tab's index again (one process per tab per tick)."""
    at = {w["index"]: w["id"] for w in wins}
    pos = {w["id"]: w["index"] for w in wins}
    for i, w in enumerate(order, start=min(at, default=0)):
        cur = pos.get(w["id"])
        if cur is None or cur == i or str(cur) in viewed or str(i) in viewed:
            continue
        # session-qualified: a bare index or @id may resolve to the Home session a window is linked into
        tmux("swap-window", "-s", f"={session}:{cur}", "-t", f"={session}:{i}")   # no -d: in tmux 3.4 -d selects it
        other = at.get(i)
        at[i], pos[w["id"]] = w["id"], i
        if other is not None:
            at[cur], pos[other] = other, cur
        else:
            at.pop(cur, None)


# ------------------------------------------------------------------ the menu
def _role_rows(session: str) -> list[str]:
    return tmux("show-options", "-qv", "-t", f"={session}:", OPT_ROLES).split()


def menu_items(session: str, pane: dict, roles: list[str], top: str, solo: set[str], client: str,
               root: str = "") -> list[str]:
    """display-menu's argument list: name, key, command (an empty name = a separator; "-name" = a heading)."""
    cd = f"cd {shlex.quote(root)} && " if root else ""
    k = lambda *a: cd + kit_cmd("cockpit", *[shlex.quote(x) for x in a])
    popup = lambda w, h, title, cmd: (f"display-popup -c '{client}' -E -w {w} -h {h} -T ' {title} ' "
                                      f"\"{cmd.replace(chr(34), chr(92) + chr(34))}\"")
    items = [
        "Add a task for your assistant" if top == "assistant" else f"Add a task for the {top}", "t",
        popup(78, 9, "New task", k("task")),
        "Open the inbox (long notes)", "i", popup("90%", "80%", "Inbox · save and close to send", k("inbox")),
        "Task board", "b", f"select-window -t ={session}:{HOME_TAB}",
        "Team status and Claude usage", "s", f"select-window -t ={session}:{STATUS_TAB}",
        "",
        "Go to a role…", "g", f"run-shell -b \"{k('menu', client, pane.get('id', ''), 'goto')}\"",
        "Bring a role in to work…", "w", f"run-shell -b \"{k('menu', client, pane.get('id', ''), 'wake')}\"",
    ]
    role = pane.get("role", "")
    if role:
        p = pane["id"]
        items += ["", f"-{pane.get('name') or role}", "", ""]
        if role in solo or role == top:
            items += ["  Restart this chat (keeps its history)", "r",
                      f"run-shell -b \"{k('pane', p, 'restart', client)}\""]
        if pane.get("ticket"):
            items += ["  Fresh chat (new, catches up from files)", "f", f"run-shell -b \"{k('pane', p, 'fresh')}\""]
        items += ["  Nudge it to carry on", "n", f"run-shell -b \"{k('pane', p, 'nudge')}\""]
        from agentrykit import logins
        extra = logins.get().chat_menu
        if extra and (role in solo or role == top):
            items += [f"  {extra}", "m",
                      f"run-shell -b \"{k('menu', client, p, 'extra')}\""]
        items += ["  Edit this role's instructions", "I",
                  popup("90%", "80%", "Role instructions", settings_cmd(root, "--role", role))]
        items += ["  Full screen on/off", "z", f"resize-pane -Z -t {p}"]
    items += ["",
              "Model / effort for a role…", "e", popup(70, 22, "Model and effort", k("models")),
              "Role instructions…", "R", popup("90%", "80%", "Role instructions", settings_cmd(root, "--section",
                                                                                              "instructions")),
              "Team rules…", "L", popup("90%", "80%", "Team rules · save and close", k("rules")),
              "Rename this project…", "N", popup(70, 9, "Rename this project", k("rename")),
              "Keys and help", "?", popup(84, 16, "Keys", k("keys", "--wait")),
              "",
              "Leave the cockpit (agents keep running)", "q", f"detach-client -t '{client}'"]
    return items


def settings_cmd(root: str, *args: str) -> str:
    cd = f"cd {shlex.quote(root)} && " if root else ""
    return cd + kit_cmd("settings", "open", *[shlex.quote(a) for a in args])


def _pane_info(pane: str) -> dict:
    from agentrykit import launch as L
    if not pane:
        return {}
    f = tmux("display-message", "-p", "-t", pane, SEP.join(["#{pane_id}", "#{" + L.OPT_ROLE + "}",
                                                            "#{" + L.OPT_TICKET + "}", "#{" + L.OPT_NAME + "}",
                                                            "#{pane_start_command}", "#{" + OPT_IDLE + "}"])).strip()
    parts = f.split(SEP)
    if len(parts) != 6 or parts[5] == "1":
        return {"id": parts[0]} if parts and parts[0] else {}
    info = dict(zip(("id", "role", "ticket", "name"), parts[:4]))
    if not info["role"]:                       # the top chat (an older cockpit set no @ak_role on it)
        m = re.search(r"agentrykit launch (\S+) --here", parts[4])
        info["role"] = m.group(1) if m else ""
    return info


def show_menu(client: str, pane: str, sub: str = "") -> int:
    from agentrykit import board as B
    from agentrykit import roles as R
    session = tmux("display-message", "-p", "-c", client, "#{session_name}").strip() or \
        tmux("display-message", "-p", "-t", pane, "#{session_name}").strip()
    root = tmux("show-options", "-qv", "-t", f"={session}:", OPT_ROOT).strip()
    label = tmux("show-options", "-qv", "-t", f"={session}:", OPT_LABEL).strip() or session
    cfg = B.kit_config(__import__("pathlib").Path(root)) if root else {}
    top = R.top_role(cfg) if cfg else "assistant"
    roles = _role_rows(session)
    rc = cfg.get("roles") or {}
    solo = {r for r, v in rc.items() if (v or {}).get("kind") == "solo"}
    if sub in ("goto", "wake"):
        items, keys = [], "123456789abcdefghijklnopqrsuvwxyz"
        for i, r in enumerate(([top] if sub == "goto" else []) + roles):
            name = R.top_chat_name(cfg, label) if r == top else r.capitalize()
            if sub == "goto":
                cmd = f"select-window -t ={session}:{HOME_TAB if r == top else r}"
            else:
                cmd = (f"run-shell -b \"{kit_cmd('dispatch', '--role', r)} >/dev/null\" ; "
                       f"display-message 'Woke the {name} chats'")
            items += [name, keys[i % len(keys)], cmd]
        title = "Go to" if sub == "goto" else "Bring in to work"
    elif sub == "extra":      # the CHAT's project (in Home the session's root is another folder)
        from agentrykit import logins
        proot = pane_root(pane) or root
        pcfg = B.kit_config(__import__("pathlib").Path(proot)) if proot != root else cfg
        title, items = logins.get().chat_menu_items(client, pane, proot, pcfg)
    elif sub.startswith("apex-"):
        from agentrykit import apex
        title, items = apex.submenu(client, pane, sub)
    else:
        info = _pane_info(pane)
        proot = pane_root(pane) if info.get("role") else ""
        if proot and proot != root:      # a chat linked in from another project (Home): ITS project's roles and root
            pcfg = B.kit_config(__import__("pathlib").Path(proot))
            top = R.top_role(pcfg) if pcfg else top
            solo = {r for r, v in (pcfg.get("roles") or {}).items() if (v or {}).get("kind") == "solo"}
            root = proot
        items, title = menu_items(session, info, roles, top, solo, client, root), label
        from agentrykit import apex
        if session == apex.SESSION:                       # Home: the projects themselves
            items[-4:-4] = apex.menu_items(client, pane)
    if not items:
        tmux("display-message", "-c", client, "Nothing to choose here.")
        return 0
    subprocess.run(["tmux", "-u", "display-menu", "-c", client, *(["-t", pane] if pane else []),
                    "-T", f"#[align=centre,bold] {title} ", "-x", "C", "-y", "C", *items], capture_output=True)
    return 0


def _pane_account(pane: str) -> str:
    """The Claude config dir a chat pane runs on: its @ak_account, else the CLAUDE_CONFIG_DIR its process runs with."""
    from agentrykit import launch as L
    from agentrykit import chatpane as CP
    acc = tmux("show-options", "-pqv", "-t", pane, L.OPT_ACCOUNT).strip()
    return acc or CP.pane_account(tmux("display-message", "-p", "-t", pane, "#{pane_pid}").strip())


# ------------------------------------------------------------------ small pop-ups and panes
def idle_pane(role: str, out=None) -> int:
    """What an empty role tab shows: one dim line, redrawn on resize, until the pane is closed."""
    import signal
    out = out or sys.stdout
    text = f"No {role} chat is running.  Alt+m → Bring a role in to work"

    def draw(*_):
        out.write("\x1b[H\x1b[2J\x1b[?25l\n  \x1b[2m" + text + "\x1b[0m")
        out.flush()
    signal.signal(signal.SIGWINCH, draw)
    draw()
    while True:
        time.sleep(3600)


def task_popup(root, cfg, inp=input, out=None) -> int:
    out = out or sys.stdout
    out.write("Type the task in plain words and press Enter. Your assistant will pick it up.\n"
              "(For something long, use 'Open the inbox' instead. Esc or empty line cancels.)\n\n")
    try:
        text = inp("> ").strip()
    except (EOFError, KeyboardInterrupt):
        return 0
    if text:
        out.write(_submit(root, cfg, text) + "\n")
        time.sleep(1.5)
    return 0


def _submit(root, cfg, text: str) -> str:
    try:
        from agentrykit import taskbox            # the task box: inbox + tell the top chat
        return str(taskbox.submit(root, cfg, text))
    except ImportError:
        from agentrykit import board as B
        from agentrykit import inbox
        item = inbox.Inbox(B.board_for(root)).add(text, by=B.human())
        return f"Added {item['id']} to the inbox."


def inbox_popup(root, cfg, editor: str | None = None) -> int:
    """An editor on an empty note; what is saved goes to the inbox as one item."""
    import tempfile
    editor = editor or os.environ.get("VISUAL") or os.environ.get("EDITOR") or "nano"
    with tempfile.NamedTemporaryFile("w+", suffix=".md", delete=False) as f:
        path = f.name
    try:
        subprocess.run([*shlex.split(editor), path])
        text = open(path, encoding="utf-8").read().strip()
    finally:
        os.unlink(path)
    if text:
        print(_submit(root, cfg, text))
        time.sleep(1.5)
    return 0


def rules_popup(root, editor: str | None = None) -> int:
    """The team rules (.agentrykit/rules.md, read by every chat) in an editor; made when missing."""
    from agentrykit import kit_import as KI
    path = KI.rules_files(root)[:1] or [KI._kit(root) / "rules.md"]
    path = path[0]
    if not path.is_file():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# Team rules\n\nOne rule per line. Every chat reads these.\n\n")
    editor = editor or os.environ.get("VISUAL") or os.environ.get("EDITOR") or "nano"
    subprocess.run([*shlex.split(editor), str(path)])
    return 0


def rename_popup(root, inp=input, out=None) -> int:
    """Rename the project everywhere it is shown (agentrykit.rename); the board and history stay."""
    from agentrykit import projects as G
    from agentrykit import rename as RN
    out = out or sys.stdout
    try:
        cur = G.resolve(str(G._main_root(root))).name
    except Exception:
        cur = root.name
    out.write(f"Now called: {cur}\nTabs, the bar, chat names, the web page and the registry all change; the "
              "board and history stay.\n\n")
    try:
        new = inp("New name (Enter cancels): ").strip()
    except (EOFError, KeyboardInterrupt):
        return 0
    if new:
        try:
            did = RN.apply(root, new)
            out.write(("\n".join(did) if did else f"already called {new}") + "\n")
        except Exception as e:  # noqa: BLE001 - shown in the pop-up, nothing changed
            out.write(f"not renamed: {e}\n")
        time.sleep(2)
    return 0


def models_popup(root, cfg, inp=input, out=None) -> int:
    from agentrykit import config as C
    out = out or sys.stdout
    roles = list((cfg.get("roles") or {}).keys())
    models = cfg.get("models") or {}
    out.write("Pick a role (the change applies from each chat's next start):\n\n")
    for i, r in enumerate(roles):
        rc = (cfg["roles"].get(r) or {})
        out.write(f"  {i + 1:2}) {r:<12} model {rc.get('model') or models.get('default', ''):<7} "
                  f"effort {rc.get('effort') or models.get('effort', '')}\n")
    n = inp("\nNumber (Enter to cancel): ").strip()
    if not n.isdigit() or not 1 <= int(n) <= len(roles):
        return 0
    role = roles[int(n) - 1]
    m = inp("\nModel — 1) opus  2) sonnet  3) haiku  (Enter keeps it): ").strip()
    e = inp("Effort — 1) low  2) medium  3) high  4) xhigh  5) max  (Enter keeps it): ").strip()
    sets = []
    if m in ("1", "2", "3"):
        sets.append(("model", ("opus", "sonnet", "haiku")[int(m) - 1]))
    if e in ("1", "2", "3", "4", "5"):
        sets.append(("effort", ("low", "medium", "high", "xhigh", "max")[int(e) - 1]))
    for k, v in sets:
        C.set_key(root, f"roles.{role}.{k}", v)
    if sets:
        out.write(f"\n{role}: " + ", ".join(f"{k} {v}" for k, v in sets) + "\n")
        time.sleep(1)
    return 0


def _pane_env(pane: str) -> dict[str, str]:
    """The AGENTRYKIT_* variables the pane's process runs with."""
    pid = tmux("display-message", "-p", "-t", pane, "#{pane_pid}").strip()
    try:
        env = procfs.read(int(pid), "environ").split(b"\0")
    except (OSError, ValueError):
        return {}
    return {k: v for k, _, v in (kv.decode("utf-8", "replace").partition("=") for kv in env)
            if k.startswith("AGENTRYKIT_")}


def pane_root(pane: str) -> str:
    """The project a chat pane belongs to: its own @ak_root, else the AGENTRYKIT_ROOT its process runs with.
    Never the clicking session's root: in Home that is the home folder, not the chat's project."""
    from agentrykit import launch as L
    return tmux("show-options", "-pqv", "-t", pane, L.OPT_ROOT).strip() or _pane_env(pane).get("AGENTRYKIT_ROOT", "")


HELPERS = re.compile(r"(?:←|<-)\s*(\d+)\s+(?:background\s+)?agents?\b")


def running_helpers(pane: str) -> int:
    """Background agents the chat has running, from Claude Code's footer ('← 2 agents'); 0 when none show."""
    tail = tmux("capture-pane", "-p", "-t", pane, "-S", "-8")
    n = [int(m) for m in HELPERS.findall(tail)]
    return n[-1] if n else 0


def _say(client: str, pane: str, text: str) -> None:
    tmux("display-message", *(["-c", client] if client else ["-t", pane]), "-d", "6000", text)


def restart_chat(root, pane: str, client: str = "", force: bool = False, role: str = "") -> int:
    """The menu's "Restart this chat": confirm first when helpers run, then restart it in place in ITS project,
    and say how it went (never silently)."""
    from agentrykit import board as B
    from agentrykit import logins
    proot = _as_pane_project(root, pane)
    if not force:
        n = running_helpers(pane)
        if n:
            again = f"cd {shlex.quote(str(proot))} && " + kit_cmd("cockpit", "pane", pane, "restart",
                                                                   shlex.quote(client or "-"), "force")
            q = f"Restarting stops {n} running helper{'s' if n != 1 else ''}; restart anyway? (y/n)"
            tmux("confirm-before", *(["-t", client] if client else []), "-p", q,
                 f"run-shell -b \"{again.replace(chr(34), chr(92) + chr(34))}\"")
            return 0
    try:
        cfg = B.kit_config(proot)
        msg = logins.get().restart_pane(proot, cfg, B.kit_state_dir(proot, cfg), pane, role)
    except Exception as e:  # noqa: BLE001 - shown to the person, nothing else changed
        _say(client, pane, f"Restart failed: {e}")
        return 1
    _say(client, pane, msg)
    return 0


def _as_pane_project(root, pane: str) -> Path:
    """Run as the chat's project (the menu runs with the server's env, which may name another project)."""
    proot = Path(pane_root(pane) or root)
    state = _pane_env(pane).get("AGENTRYKIT_STATE_DIR")
    if state:
        os.environ["AGENTRYKIT_STATE_DIR"] = state
    elif os.environ.get("AGENTRYKIT_ROOT") != str(proot):
        os.environ.pop("AGENTRYKIT_STATE_DIR", None)
    os.environ["AGENTRYKIT_ROOT"] = str(proot)
    return proot


def extra_line(root, pane: str, client: str, choice: str, role: str = "") -> int:
    """The menu's extra line (logins.chat_menu): do it to the chat in ITS project and say how it went, a
    refusal or failure too (never silently)."""
    from agentrykit import board as B
    from agentrykit import logins
    proot = _as_pane_project(root, pane)
    try:
        cfg = B.kit_config(proot)
        msg = logins.get().chat_menu_do(proot, cfg, B.kit_state_dir(proot, cfg), pane, choice, role)
    except Exception as e:  # noqa: BLE001 - shown to the person, nothing else changed
        _say(client, pane, f"{logins.get().chat_menu_failed}: {e}")
        return 1
    _say(client, pane, msg)
    return 0


def pane_action(root, cfg, pane: str, act: str, client: str = "", force: str = "") -> int:
    from agentrykit import board as B
    from agentrykit import watcher as W
    info = _pane_info(pane)
    role, tid = info.get("role", ""), info.get("ticket", "")
    client = "" if client == "-" else client
    if not role:
        tmux("display-message", "Not a chat pane.")
        return 0
    if act == "nudge":
        why = W.type_message(pane, "Check the board and your ticket, then carry on with your work.", cfg=cfg,
                             owner_asked=True)      # chosen from the menu just now
        if why:
            tmux("display-message", f"Not nudged: {why}")
    elif act == "restart":
        return restart_chat(root, pane, client, force == "force", role)
    elif act == "extra":                      # the menu's extra line (logins.chat_menu)
        return extra_line(root, pane, client, force, role)
    elif act == "fresh" and tid:
        B.board_for(root).requeue(tid, note="fresh chat (cockpit menu)")
        from agentrykit import launch as L
        L.retire_pane(cfg, pane, "a fresh chat takes the ticket over (cockpit menu)", grace=10)
    return 0
