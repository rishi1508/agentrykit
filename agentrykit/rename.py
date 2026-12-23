"""Rename a project everywhere AgentryKit shows its name.

    ak projects rename <name> <new>      # also: the settings screen's project.name

`apply(root, new)` does every step in one call; each step is idempotent, and the rename in progress is
recorded first in <state>/renamed.json, so a re-run finishes a half-done rename and a finished one is a
no-op. Sites:

 1 config project.name           2 registry row name
 3 tmux session: no step; it is keyed by the folder (agentrykit-<project key>) and keeps its name
 4 tmux windows named <old>...   5 live chats: `/rename <new chat name>` typed into each pane (the top chat found
   by watcher.lead_pane, the exact pane), plus
 9 one line "The project is now called <new>." (both through rename_live, which tests stub)
 7 open tickets' owner / claim.owner: the old prefix rewritten (one board lock)
11 notes are history and stay; every open ticket gets a note `renamed <old> → <new>`, and the cockpit
   header shows "formerly <old>" for FORMERLY_DAYS (read from renamed.json)
13 main is told through its outbox (_home/outbox/_main/main), when the project is registered
Not touched: the folder, the git repo, the state dir id (folder-based), env AGENTRYKIT_NAME of running
chats (the board owner field is the truth; new chats get the new name).
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import shutil
from pathlib import Path

FORMERLY_DAYS = 7
OPEN = ("new", "triaged", "in-progress", "review", "blocked", "parked")


class RenameError(ValueError):
    pass


def _state(root: Path) -> Path:
    from agentrykit import board as B
    return B.kit_state_dir(root)


def record(root: Path) -> dict | None:
    """The last rename of this project ({from, to, at}), or None."""
    f = _state(root) / "renamed.json"
    try:
        return json.loads(f.read_text())
    except (OSError, ValueError):
        return None


def formerly(root: Path, current: str, now: _dt.datetime | None = None) -> str:
    """The old name while a rename is younger than FORMERLY_DAYS (and still the current name), else ""."""
    r = record(root)
    if not r or r.get("to") != current or not r.get("from") or r["from"] == current:
        return ""
    try:
        at = _dt.datetime.fromisoformat(r["at"])
    except (KeyError, ValueError):
        return ""
    now = now or _dt.datetime.now(at.tzinfo)
    return r["from"] if now - at < _dt.timedelta(days=FORMERLY_DAYS) else ""


def swap(text: str, old: str, new: str, seps: tuple[str, ...] = (" ", "'s")) -> str | None:
    """`text` with its leading project name `old` replaced ("acme Developer · T-3", "acme's Assistant"), else None."""
    for sep in seps:
        if text.startswith(old + sep):
            return new + text[len(old):]
    return new if text == old else None


def check_name(new: str) -> str:
    new = (new or "").strip()
    if not new:
        raise RenameError("the new name is empty")
    if any(not c.isprintable() for c in new) or len(new) > 80:
        raise RenameError("a project name is one line of at most 80 characters, without control characters")
    if "/" in new or "\\" in new or new.startswith("."):
        raise RenameError("a project name is a name, not a path: no '/' or '\\', and it does not start with '.'")
    return new


# ---------------------------------------------------------------- tmux (all through launch.tmux)
def _tmux(*args: str) -> str:
    from agentrykit import launch as L
    if not shutil.which("tmux"):
        return ""
    try:
        return L.tmux(*args, check=False)
    except L.LaunchError:
        return ""


def _sessions() -> set[str]:
    return set(_tmux("list-sessions", "-F", "#{session_name}").split())


def rename_live(pane: str, chat_name: str, line: str) -> bool:
    """Type `/rename <chat_name>` and then `line` into a live chat. One function, so tests stub it."""
    from agentrykit import watcher as W
    return W._send_tmux(pane, f"/rename {chat_name}") and W._send_tmux(pane, line)


def _chat_name(cfg: dict, root: Path, top: str, old: str, new: str, row: dict) -> str:
    from agentrykit import dispatch as D
    from agentrykit import roles as RO
    swapped = swap(row.get("name") or "", old, new)
    if swapped:
        return swapped
    if row.get("ticket"):
        return D.worker_name(cfg, row.get("role") or row["window"].split("-")[0], row["ticket"])
    if row.get("window") in ("home", top):
        return RO.top_chat_name(cfg, root.name)
    role = row.get("role") or row.get("window") or ""
    return f"{new} {role.capitalize()}"


def _tmux_steps(root: Path, cfg_old: dict, cfg_new: dict, old: str, new: str) -> list[str]:
    from agentrykit import cockpitbar as CB
    from agentrykit import launch as L
    from agentrykit import roles as RO
    from agentrykit import watcher as W
    did = []
    s_new = L.session_name(cfg_new)                     # the same as cfg_old's: keyed by the folder
    if s_new not in _sessions():
        return did
    for line in _tmux("list-windows", "-t", f"={s_new}", "-F", "#{window_id}" + L.SEP + "#{window_name}").splitlines():
        wid, _, wname = line.partition(L.SEP)
        to = swap(wname, old, new, (" ", "'s", "-"))
        if to:
            _tmux("rename-window", "-t", wid, to)
            did.append(f"window {wname} -> {to}")
    label = L.project_label(cfg_new)                    # the header, the tab title, the menu title: set at start
    if _tmux("show-options", "-qv", "-t", f"={s_new}:", CB.OPT_LABEL).strip() != label.replace("#", "##"):
        L.own_session(s_new, label)
        did.append(f"header and tab title -> {label}")
    top = RO.top_role(cfg_new)
    lead = W.lead_pane(cfg_new)                         # the exact top chat pane (never `=sess:win.0`)
    out = _tmux("list-panes", "-s", "-t", f"={s_new}", "-F", L._PANE_FMT)
    for line in out.splitlines():
        f = line.split(L.SEP)
        if len(f) != 7:
            continue
        row = dict(zip(("pane", "pid", "window", "ticket", "role", "account", "name"), f))
        if not (row["ticket"] or row["role"] or row["window"] in ("home", top)):
            continue                                   # the board pane, a shell: not a chat
        if row["window"] in ("home", top) and row["pane"] != lead:
            continue                                   # the board split beside the top chat
        name = _chat_name(cfg_new, root, top, old, new, row)
        if row["name"] == name:
            continue                                   # already renamed (a re-run)
        if rename_live(row["pane"], name, f"The project is now called {new}."):
            _tmux("set-option", "-p", "-t", row["pane"], L.OPT_NAME, name)
            did.append(f"chat {row['pane']} -> {name}")
    return did


# ---------------------------------------------------------------- the board
def _board_steps(state: Path, old: str, new: str) -> list[str]:
    from agentrykit import board as B
    b = B.Board(state)
    did = []
    note = f"renamed {old} → {new}"
    ts = B.now()
    with b.lock():
        for t in b.all():
            if t["status"] not in OPEN:
                continue
            changed = False
            for holder in (t, t.get("claim") or {}):
                to = swap(holder.get("owner") or "", old, new)
                if to:
                    holder["owner"] = to
                    changed = True
            if not any(n.get("text") == note for n in t.get("notes") or []):
                t.setdefault("notes", []).append({"at": ts, "by": "ak", "text": note})
                changed = True
            if changed:
                t["updated"] = ts
                b._write(t)
                did.append(t["id"])
    return [f"{len(did)} open ticket(s) noted"] if did else []


def _tell_main(key: str, old: str, new: str, root: Path) -> None:
    from agentrykit import _ccommon as K
    from agentrykit import projects as PJ
    box = PJ.home_dir() / "outbox" / "_main"
    box.mkdir(parents=True, exist_ok=True)
    text = f"project {old} is now called {new} (key {key}, {root})"
    with K.file_lock(box / ".lock"):
        f = box / "main"
        if f.is_file() and any(json.loads(x).get("text") == text for x in f.read_text().splitlines() if x.strip()):
            return
        with f.open("a") as fh:
            fh.write(json.dumps({"at": K.iso(), "by": "ak", "text": text}, ensure_ascii=False) + "\n")


def _move_legacy_state(root: Path, cfg: dict) -> list[str]:
    """A state dir keyed by the old project.name (an older kit's) moves to the folder-based one, entry by entry."""
    from agentrykit import board as B
    from agentrykit import util
    if util.state_override(root):
        return []
    legacy, d = B.legacy_state_dir(root, cfg), util.state_dir(root)
    if not legacy or not legacy.is_dir():
        return []
    for entry in legacy.iterdir():
        if not (d / entry.name).exists():
            os.replace(entry, d / entry.name)
    left = list(legacy.iterdir())
    if not left:
        legacy.rmdir()
    return [f"state moved from {legacy} to {d}" + (f" ({len(left)} clashing entries left there)" if left else "")]


# ---------------------------------------------------------------- the one call
def apply(root: Path, new: str) -> list[str]:
    """Rename the project at `root` to `new` at every name site. Returns what it did (empty = nothing to do)."""
    from agentrykit import board as B
    from agentrykit import registry as R
    new = check_name(new)
    root = Path(root)
    cfg = B.kit_config(root)
    current = cfg["project"]["name"]
    did = _move_legacy_state(root, cfg)
    state = _state(root)
    try:
        return did + _apply(root, cfg, state, current, new)
    except R.RegistryError as e:
        raise RenameError(str(e)) from None


def _apply(root: Path, cfg: dict, state: Path, current: str, new: str) -> list[str]:
    from agentrykit import board as B
    from agentrykit import config as C
    from agentrykit import launch as L
    from agentrykit import registry as R
    from agentrykit import util
    rec = record(root) or {}
    # a half-done rename to `new`: finish it from the name it started at
    old = rec["from"] if rec.get("to") == new and current == new and rec.get("from") else current
    did = []
    if R.exists():
        for p in R.load():
            if p.name.lower() == new.lower() and p.root != Path(util.git_common_root(root) or root).resolve():
                raise RenameError(f"another project is already called {p.name} ({p.root})")
    cfg_new = B._merge(cfg, {"project": {"name": new}})
    if old != new and rec.get("to") != new:
        util.atomic_write(state / "renamed.json", json.dumps(
            {"from": old, "to": new, "at": _dt.datetime.now().astimezone().isoformat(timespec="seconds")}) + "\n")
    # the registry first: it takes the name under its lock, so of two renames to one name only one goes on
    reg = None
    if R.is_registered(root):
        p = R.resolve(util.project_id(root))
        if p.name != new:
            R.set_name(p.key, new, unique=True)
            reg = (p.key, p.name)
    if current != new:
        try:
            C.set_key(root, "project.name", new)
        except BaseException:
            if reg:
                R.set_name(*reg)                       # give the name back: the config still has the old one
            raise
        did.append(f"config project.name = {new}")
    if reg:
        did.append(f"registry {reg[0]}: name = {new}")
    if old == new:
        return did
    did += _tmux_steps(root, B._merge(cfg, {"project": {"name": old}}), cfg_new, old, new)
    did += _board_steps(state, old, new)
    if R.is_registered(root):
        _tell_main(util.project_id(root), old, new, root)
    return did
