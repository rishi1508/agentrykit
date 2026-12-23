"""The command palette's registry: every action the TUI offers, in one list.

Each screen asks this list rather than keeping its own: the board pane's keys, its `?` overlay, its help bar and
the palette (`:` or Ctrl-P on the board pane) all read it, so an action registered here is reachable from the
TUI without a shell command. A plugin or another screen adds its own with `register()`:

    from agentrykit import palette
    palette.register(palette.Entry("deploys.pause", "Pause deploys", group="Settings", run=my_fn))

An entry with `run` is run by whoever shows it, with a `Context` (the project root, the board, the selected
ticket, and `ask`/`say` for prompts and messages: the terminal is in normal line mode while it runs). An entry
without `run` is handled by the screen itself (moving, opening a ticket, the overlay).
"""
from __future__ import annotations

import dataclasses
import re
from pathlib import Path
from typing import Any, Callable

GROUPS = ("Board", "Ticket", "Inbox", "View", "Settings")   # the order the overlay and the palette show them in


@dataclasses.dataclass
class Context:
    root: Path | None
    board: Any                                    # agentrykit.board.Board
    ticket: dict | None
    ask: Callable[[str], str]
    say: Callable[[str], None]


@dataclasses.dataclass(frozen=True)
class Entry:
    name: str                                     # unique, dotted: "ticket.note", "settings.caps"
    title: str                                    # what a person reads: "Add a note"
    key: str = ""                                 # its key on the board pane ("" = palette only)
    group: str = "Board"
    hint: str = ""                                # one short line, shown in the palette beside the title
    ticket: bool = False                          # needs a selected ticket
    when: Callable[[dict | None], bool] | None = None   # shown only when this says yes (given the ticket)
    run: Callable[[Context], Any] | None = None
    help: bool = True                             # listed in the `?` overlay
    foot: int = 0                                 # > 0: in the help bar, lower first (the bar drops the rest)
    short: str = ""                               # its word in the help bar ("new"); default: the title's first


_REG: dict[str, Entry] = {}
_PROVIDERS: list[Callable[[], list[Entry]]] = []  # entries made on demand (the settings sections, from config)


class PaletteError(ValueError):
    pass


def register(entry: Entry, *, replace: bool = False) -> Entry:
    """Add one entry. A taken name, or a key another entry already uses, is refused unless `replace`."""
    if not re.fullmatch(r"[a-z][a-z0-9_.-]*", entry.name):
        raise PaletteError(f"palette entry name {entry.name!r}: lowercase, dotted")
    if entry.group not in GROUPS:
        raise PaletteError(f"palette entry {entry.name}: group {entry.group!r} is not one of {', '.join(GROUPS)}")
    if not replace:
        if entry.name in _REG:
            raise PaletteError(f"palette entry {entry.name} is already registered")
        clash = entry.key and next((e for e in _REG.values() if e.key == entry.key), None)
        if clash:
            raise PaletteError(f"key {key_label(entry.key)} is taken by {clash.name}")
    _REG[entry.name] = entry
    return entry


def unregister(name: str) -> None:
    _REG.pop(name, None)


def provide(fn: Callable[[], list[Entry]]) -> None:
    """Entries listed fresh each time (they depend on config); never bound to a key."""
    if fn not in _PROVIDERS:
        _PROVIDERS.append(fn)


def entries(group: str | None = None) -> list[Entry]:
    """Every entry, grouped in GROUPS order, then in the order registered."""
    out = list(_REG.values())
    for fn in _PROVIDERS:
        try:
            out += [e for e in fn() if e.name not in _REG]
        except Exception:  # noqa: BLE001 - a broken provider (a bad config) must not take the palette down
            continue
    out.sort(key=lambda e: GROUPS.index(e.group))
    return [e for e in out if group is None or e.group == group]


def get(name: str) -> Entry | None:
    return _REG.get(name) or next((e for e in entries() if e.name == name), None)


def by_key(key: str) -> Entry | None:
    return next((e for e in _REG.values() if e.key and e.key == key), None)


def usable(e: Entry, ticket: dict | None) -> bool:
    if e.ticket and not ticket:
        return False
    return e.when is None or bool(e.when(ticket))


def key_label(k: str) -> str:
    named = {"\r": "Enter", "\n": "Enter", "\x1b": "Esc", "\x10": "Ctrl-P", "\x03": "Ctrl-C", " ": "Space",
             "\x1b[A": "↑", "\x1b[B": "↓"}
    if k in named:
        return named[k]
    if len(k) == 1 and ord(k) < 32:
        return "Ctrl-" + chr(ord(k) + 64)
    return k


def _score(query: str, e: Entry) -> int | None:
    """Lower is better; None = no match. Every word of the query must match the title, name, group or hint."""
    hay = f"{e.title} {e.name} {e.group} {e.hint}".lower()
    total = 0
    for w in query.lower().split():
        if e.title.lower().startswith(w):
            s = 0
        elif re.search(r"\b" + re.escape(w), hay):
            s = 1
        elif w in hay:
            s = 2
        else:
            it = iter(e.title.lower())
            if not all(c in it for c in w):          # the title's letters in order: "adt" finds "Add a ticket"
                return None
            s = 3
        total += s
    return total


def search(query: str, ticket: dict | None = None, items: list[Entry] | None = None) -> list[Entry]:
    """What the palette lists for `query`: usable entries only, best match first, the registry order otherwise."""
    pool = [e for e in (entries() if items is None else items) if usable(e, ticket)]
    if not query.strip():
        return pool
    scored = [(s, i, e) for i, e in enumerate(pool) if (s := _score(query, e)) is not None]
    return [e for _, _, e in sorted(scored, key=lambda x: (x[0], x[1]))]


def help_lines(extra: list[tuple[str, str]] | None = None) -> list[str]:
    """The `?` overlay's key list, by group: '  n  Add a ticket'. `extra` = the screen's own keys first."""
    lines: list[str] = []
    if extra:
        lines += ["Keys"] + [f"  {k}  {t}" for k, t in extra]
    for g in GROUPS:
        es = [e for e in entries(g) if e.help]
        if not es:
            continue
        lines += ["", g] if lines else [g]
        keyed = [e for e in es if e.key]
        lines += [f"  {key_label(e.key)}  {e.title}" for e in keyed]
        rest = len(es) - len(keyed)
        if rest:
            lines.append(f"  :  {rest} more in the palette")
    return lines


def foot_items() -> list[tuple[str, str]]:
    """The help bar's entries, most important first: (key label, short word)."""
    es = sorted((e for e in _REG.values() if e.foot and e.key), key=lambda e: e.foot)
    return [(key_label(e.key), e.short or e.title.split()[0].lower()) for e in es]


def reset_for_tests() -> dict:
    """Snapshot the registry; `restore()` puts it back (tests register their own entries)."""
    return {"reg": dict(_REG), "prov": list(_PROVIDERS)}


def restore(snap: dict) -> None:
    _REG.clear()
    _REG.update(snap["reg"])
    _PROVIDERS[:] = snap["prov"]
