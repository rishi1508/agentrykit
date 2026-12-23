"""The Home session (`agentrykit-home`) shows every registered project as a tab.

A running project's tab IS that project's own home window, linked in (`tmux link-window`): the same panes and the
same chat, not a copy. Marks: orange = the project's cockpit is running, ● its top chat is replying now, ○ open and
idle; grey = not running, a placeholder tab whose pane offers to start the project's cockpit. Order: main, status,
the running projects, then the rest (a tab someone is looking at never moves).

Home never kill-windows a linked tab (that would close the project's chat): it only unlinks one, when its project
leaves the registry. A linked window whose project session has ended is left in Home alone by tmux, chats and all;
that orphan is killed, finishing the project's own `ak down` (launch.kill_session also kills it right away).

The tab formats are session-aware, so the same window still looks like a normal "home" tab in the project's own
session. `cockpitbar.tick` calls `tick()` for the Home session; the ☰ menu adds start / add / rename / pause /
remove a project (`menu_items`), so the owner never needs `ak projects` in a terminal.
"""
from __future__ import annotations

import os
import shlex
import subprocess
import sys

from agentrykit import cockpitbar as CB
from agentrykit import launch as L
from agentrykit import registry as R

SESSION = "agentrykit-home"
OPT_KEY = "@apex_key"          # window option: the project this tab is for
OPT_NAME = "@apex_name"        # window option: the project's name, as the tab shows it
OPT_LIVE = "@apex_live"        # window option: 0 not running, 1 open and idle, 2 the top chat is replying
OPT_LINKED = "@apex_linked"    # window option: "1" = a project's own home window, linked in
SEP = CB.SEP

_IN_APEX = "#{==:#{session_name}," + SESSION + "}"
_ORANGE = "#[fg=colour208#,bold] #{@apex_name} #{?#{==:#{@apex_live},2},#[fg=colour46]●,#[fg=colour250]○}#[default] "
_GREY = "#[fg=colour242] #{@apex_name} "
_ORANGE_CUR = "#[bg=colour208#,fg=colour16#,bold] #{@apex_name} #{?#{==:#{@apex_live},2},●,○} "
_GREY_CUR = "#[bg=colour242#,fg=colour16#,bold] #{@apex_name} "
# in Home: the project's name and marks; anywhere else (the project's own session): the cockpit's normal tab look
TAB_FMT = f"#{{?{_IN_APEX},#{{?#{{==:#{{@apex_live}},0}},{_GREY},{_ORANGE}}},{CB.TAB_FMT}}}"
TAB_CUR_FMT = f"#{{?{_IN_APEX},#{{?#{{==:#{{@apex_live}},0}},{_GREY_CUR},{_ORANGE_CUR}}},{CB.TAB_CUR_FMT}}}"


def tmux(*args: str) -> str:
    return L.tmux(*args, check=False)


def project_session(p: R.Project) -> str:
    return L.session_name({"project": {"root": str(p.root)}})


def _projects() -> list[R.Project]:
    try:
        return [p for p in R.load() if not p.missing]
    except R.RegistryError:
        return []


def _windows() -> list[dict]:
    """Home's tabs, in order."""
    rows = tmux("list-windows", "-t", f"={SESSION}", "-F", SEP.join([
        "#{window_id}", "#{window_index}", "#{window_name}", "#{window_linked_sessions}", "#{" + OPT_KEY + "}",
        "#{" + OPT_LINKED + "}"]))
    wins: dict[str, dict] = {}
    for r in rows.splitlines():
        f = r.split(SEP)
        if len(f) == 6:
            wins.setdefault(f[0], {"id": f[0], "index": int(f[1] or 0), "name": f[2], "sessions": int(f[3] or 1),
                                   "key": f[4], "linked": f[5] == "1"})
    return sorted(wins.values(), key=lambda w: w["index"])


def _viewed() -> set[str]:
    return {ln.split(SEP)[1] for ln in tmux("list-clients", "-F", "#{session_name}" + SEP + "#{window_index}")
            .splitlines() if SEP in ln and ln.split(SEP)[0] == SESSION}


def _home_window(sess: str) -> str:
    """The project's own home window (the top chat and the board), or "" when its cockpit is not running."""
    if not L._has(sess):
        return ""
    for ln in tmux("list-windows", "-t", f"={sess}", "-F", "#{window_id} #{window_name}").splitlines():
        wid, _, name = ln.partition(" ")
        if name == CB.HOME_TAB:
            return wid
    return ""


def _set(wid: str, opts: dict[str, str]) -> None:
    CB.sync_win_opts(wid, opts)


def _look(wid: str, p: R.Project) -> dict[str, str]:
    # @ak_look: cockpitbar.tab_look must not put the plain look back over this one
    return {OPT_KEY: p.key, OPT_NAME: p.name.replace("#", "##"), "window-status-format": TAB_FMT,
            "window-status-current-format": TAB_CUR_FMT, "@ak_look": "1", "automatic-rename": "off",
            "allow-rename": "off"}


def _panes(wid: str) -> list[dict]:
    rows = tmux("list-panes", "-t", wid, "-F", SEP.join(["#{pane_id}", "#{pane_dead}", "#{" + L.OPT_ROLE + "}",
                                                          "#{pane_current_command}"]))
    return [dict(zip(("pane", "dead", "role", "cmd"), r.split(SEP))) for r in rows.splitlines() if r.count(SEP) == 3]


def _cue(panes: list[dict], capture) -> str:
    chats = [p for p in panes if p["dead"] != "1" and (p["role"] or "claude" in p["cmd"])]
    n, _, _ = CB._cue([{"pane": p["pane"], "dead": "0", "idle": ""} for p in chats], capture)
    return "2" if n == 2 else "1"


def placeholder_command(p: R.Project) -> list[str]:
    return [sys.executable, "-m", "agentrykit", "home", "placeholder", p.key]


def _remove(w: dict) -> None:
    """Take a tab out of Home: a linked one is only unlinked (the project keeps it), a placeholder is closed."""
    if w["linked"] and w["sessions"] > 1:
        tmux("unlink-window", "-t", f"={SESSION}:{w['index']}")
    else:
        tmux("kill-window", "-t", f"={SESSION}:{w['id']}")


def tick(capture=None) -> None:
    capture = capture or CB._capture
    if not L._has(SESSION):
        return
    projects = _projects()
    keys = {p.key for p in projects}
    wins = _windows()
    viewed = _viewed()
    for w in wins:
        if not w["key"]:
            continue
        if w["linked"] and w["sessions"] <= 1:
            # its project session ended and tmux left the window here, chats running: finish that close
            tmux("kill-window", "-t", f"={SESSION}:{w['id']}")
            w["gone"] = True
        elif w["key"] not in keys:
            _remove(w)
            w["gone"] = True
    wins = [w for w in wins if not w.get("gone")]
    for p in projects:
        mine = [w for w in wins if w["key"] == p.key]
        home = _home_window(project_session(p))
        if home:
            have = next((w for w in wins if w["id"] == home), None)    # already here (also: linked by hand)
            if not have:
                at, show = "", False
                for w in mine:              # its placeholder (or a stale link): the real tab takes its place
                    at, show = at or str(w["index"]), show or str(w["index"]) in viewed
                    _remove(w)
                tmux("link-window", "-d", "-s", f"={project_session(p)}:{home}", "-t", f"={SESSION}:{at}")
                if show:
                    tmux("select-window", "-t", f"={SESSION}:{home}")
            else:
                for w in mine:              # a placeholder left beside a tab linked by hand
                    if w["id"] != home:
                        _remove(w)
            _set(home, {**_look(home, p), OPT_LINKED: "1", OPT_LIVE: _cue(_panes(home), capture)})
        else:
            for w in mine[1:]:
                _remove(w)
            if mine and mine[0]["linked"]:
                _remove(mine[0])
                mine = []
            if mine:
                wid = mine[0]["id"]
            else:
                wid = tmux("new-window", "-d", "-t", f"={SESSION}:", "-n", p.name, "-P", "-F", "#{window_id}",
                           "-c", str(p.root), *_pane_env(), *placeholder_command(p)).strip()
                if not wid:
                    continue
            _set(wid, {**_look(wid, p), OPT_LINKED: "0", OPT_LIVE: "0"})
    _sort(projects)


def _pane_env() -> list[str]:
    env = {"PYTHONPATH": L._kit_pythonpath()}
    for k in ("AGENTRYKIT_REGISTRY", "AGENTRYKIT_PROFILE", "XDG_CONFIG_HOME"):
        if os.environ.get(k):
            env[k] = os.environ[k]
    env.update(L.utf8_env())
    return [x for k, v in env.items() for x in ("-e", f"{k}={v}")]


def order(wins: list[dict], projects: list[R.Project]) -> list[dict]:
    """main, status (Home's own tabs, as they are), the running projects, then the ones not running."""
    rank = {p.key: i for i, p in enumerate(projects)}
    own = [w for w in wins if not w["key"]]
    proj = sorted((w for w in wins if w["key"]), key=lambda w: (not w["linked"], rank.get(w["key"], 1 << 20)))
    return own + proj


def _sort(projects: list[R.Project]) -> None:
    wins = _windows()
    viewed = _viewed()
    CB.place(SESSION, wins, order(wins, projects), viewed)


# ------------------------------------------------------------------ the placeholder pane
def _start_env() -> dict[str, str]:
    env = dict(os.environ)
    for k in ("AGENTRYKIT_HOME", "AGENTRYKIT_ROLE", "AGENTRYKIT_NAME", "AGENTRYKIT_STATE_DIR", "AGENTRYKIT_ROOT"):
        env.pop(k, None)
    return env


def placeholder(key: str, inp=input, out=None, run=subprocess.run) -> int:
    """What a grey tab shows: the project is not running; Enter starts its cockpit (Home then links it in)."""
    out = out or sys.stdout
    try:
        p = R.resolve(key)
    except R.RegistryError as e:
        out.write(f"\n  {e}\n")
        out.flush()
        return 1
    while True:
        out.write(f"\x1b[H\x1b[2J\n  \x1b[2m{p.name} is not running.\x1b[0m  Press Enter to start its cockpit.\n\n  ")
        out.flush()
        try:
            inp("")
        except (EOFError, KeyboardInterrupt):
            return 0
        out.write(f"Starting {p.name}…\n")
        out.flush()
        r = run([sys.executable, "-m", "agentrykit", "up", "--no-attach"], cwd=str(p.root), env=_start_env(),
                capture_output=True, text=True)
        if r.returncode == 0:
            out.write(f"  {p.name} is starting; this tab becomes its home in a few seconds.\n")
            out.flush()
            try:
                inp("")
            except (EOFError, KeyboardInterrupt):
                return 0
        else:
            out.write("  Could not start it:\n  " + ((r.stderr or r.stdout).strip()[-600:] or f"exit {r.returncode}")
                      + "\n  Press Enter to try again.\n")
            out.flush()
            try:
                inp("")
            except (EOFError, KeyboardInterrupt):
                return 0


# ------------------------------------------------------------------ the ☰ menu's project section
def menu_items(client: str, pane: str) -> list[str]:
    sub = lambda s: f"run-shell -b \"{CB.kit_cmd('cockpit', 'menu', shlex.quote(client), shlex.quote(pane), s)}\""
    pop = lambda title, *a: (f"display-popup -c '{client}' -E -w 78 -h 9 -T ' {title} ' "
                             f"\"{CB.kit_cmd('cockpit', 'apex', *a)}\"")
    return ["", "-Projects", "", "",
            "  Start a project's cockpit…", "p", sub("apex-start"),
            "  Add a project…", "a", pop("Add a project", "add"),
            "  Rename a project…", "n", sub("apex-rename"),
            "  Pause or resume a project…", "u", sub("apex-pause"),
            "  Remove a project…", "x", sub("apex-remove")]


def submenu(client: str, pane: str, sub: str) -> tuple[str, list[str]]:
    """(title, items) for the project pickers; 'apex-remove:<key>' asks to confirm."""
    q = shlex.quote
    run = lambda *a: f"run-shell -b \"{CB.kit_cmd(*[q(x) for x in a])} >/dev/null 2>&1\""
    if sub.startswith("apex-remove:"):
        p = R.resolve(sub.split(":", 1)[1])
        return f"Remove {p.name}?", [
            f"Yes, forget {p.name} (its folder and board stay)", "y",
            run("projects", "remove", p.key) + f" ; display-message 'Forgot {p.name}'",
            "Cancel", "c", ""]
    keys, items = "123456789abcdefghijklmnopqrstuvwxyz", []
    for i, p in enumerate(_projects()):
        k = keys[i % len(keys)]
        if sub == "apex-start":
            if _home_window(project_session(p)):
                continue
            items += [p.name, k, f"run-shell -b \"cd {q(str(p.root))} && {CB.kit_cmd('up', '--no-attach')} "
                                 f">/dev/null 2>&1\" ; display-message 'Starting {p.name}'"]
        elif sub == "apex-rename":
            items += [p.name, k, f"display-popup -c '{client}' -E -w 78 -h 9 -T ' Rename {p.name} ' "
                                 f"\"{CB.kit_cmd('cockpit', 'apex', 'rename', q(p.key))}\""]
        elif sub == "apex-pause":
            verb = "resume" if p.paused else "pause"
            items += [f"{verb.capitalize()} {p.name}", k,
                      run("projects", verb, p.key) + f" ; display-message '{p.name}: {verb}d'"]
        elif sub == "apex-remove":
            items += [p.name, k, f"run-shell -b \"{CB.kit_cmd('cockpit', 'menu', q(client), q(pane), 'apex-remove:' + p.key)}\""]
    title = {"apex-start": "Start a project", "apex-rename": "Rename", "apex-pause": "Pause or resume",
             "apex-remove": "Remove a project"}.get(sub, "Projects")
    return title, items


def prompt(verb: str, key: str = "", inp=input, out=None, run=subprocess.run) -> int:
    """The popups behind 'Add a project…' (a folder) and 'Rename a project…' (a new name)."""
    out = out or sys.stdout
    ask = "Folder of the project to add (it must hold .agentrykit/):" if verb == "add" else "New name:"
    out.write(ask + "\n(Empty line or Esc cancels.)\n\n")
    try:
        text = inp("> ").strip()
    except (EOFError, KeyboardInterrupt):
        return 0
    if not text:
        return 0
    argv = ["projects", "add", os.path.expanduser(text)] if verb == "add" else ["projects", "rename", key, text]
    r = run([sys.executable, "-m", "agentrykit", *argv], capture_output=True, text=True)
    out.write(((r.stdout or "") + (r.stderr or "")).strip() + "\n")
    out.flush()
    import time
    time.sleep(2)
    return r.returncode
