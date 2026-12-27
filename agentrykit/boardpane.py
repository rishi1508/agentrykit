"""The live board pane (`ak board list --watch N`, the right side of the cockpit).

Built for a narrow pane (40% of an 80-column window is 32 columns): one row per ticket, never wrapped:

    12:04 · 2 running · 3 queued
    2 need you: ACME-3 asks "Stripe or Razorpay for…
    ▲ ACME-3  Payments: pick a provider        5m
    ◆ ACME-4  Dark mode                        1h
    ● ACME-2  Add /health                      3h
    ○ ACME-1  Exploratory test of the new c…   2d
    ↑↓ move · Enter details · ? help · q close

What needs you comes first. Each status has its own mark, so colour is never the only signal. A redraw
moves the cursor home and rewrites each line in place (erasing only that line's tail), so the pane does
not flicker. Keys: ↑/↓ or j/k move, Enter details, a answer, r review, s settings, ? help, q or Ctrl-C
close (`ak cockpit` brings the pane back). Every board action has a key too (g slots and merge queue, n add,
c note, t status, b block, p park, u requeue, T take, R release, i/I inbox, m channel, L rules, M import, v plugin
panels: Tab next panel, each panel's own keys), all listed in `?`; `:` or
Ctrl-P opens the command palette, which lists every action and every settings section. The actions live in
agentrykit/palette.py's registry.
"""
from __future__ import annotations

import contextlib
import datetime as _dt
import os
import re
import shutil
import sys
import textwrap
import time

from agentrykit import board as B
from agentrykit import logins, needs, palette, term

MARKS = {  # status -> (mark, colour)
    "blocked": ("▲", "1;31"), "review": ("◆", "36"), "in-progress": ("●", "32"),
    "new": ("○", ""), "triaged": ("○", ""), "parked": ("–", "2"), "done": ("✓", "2"),
}
WORDS = (("▲", "blocked: needs an answer"), ("◆", "review: check it"), ("●", "in progress"),
         ("○", "queued"), ("–", "parked"), ("✓", "done"))
KEYS = {"j": "down", "k": "up", "\x1b[B": "down", "\x1b[A": "up", "\r": "details", "\n": "details",
        "a": "answer", "r": "review", "s": "settings", "g": "slots", "x": "spare", "f": "freeze", "+": "allow", "L": "rules",
        "v": "panels", "?": "help", "q": "close", "\x1b": "back", "\x03": "close", ":": "palette", "\x10": "palette"}
_RANK = {"blocked": 1, "in-progress": 2, "review": 3, "new": 4, "triaged": 4, "parked": 5, "done": 6}
# The groups, in the order the cockpit shows them: heading, statuses. Done is one line of ids.
GROUPS = (("Blocked", ("blocked",)), ("Being worked on", ("in-progress",)),
          ("Built, waiting to ship or for your check", ("review",)), ("Queued", ("new", "triaged")),
          ("Parked (waiting on something)", ("parked",)))
DONE_DAYS = 3
FOOT = "↑↓ move · Enter details · ? help · q close"
FOOTS = (FOOT, "↑↓ · Enter open · ? help · q close", "Enter open · ? help · q", "? help · q close")
LEGACY = {"ticket.answer": "answer", "ticket.review": "review", "settings.open": "settings"}   # what View.key returns


def foots() -> tuple[str, ...]:
    """The help bar, longest first: the registry's main keys (n new · : commands …), then the plain ones."""
    main = palette.foot_items()
    out = []
    for n in range(len(main), 0, -1):
        mid = " · ".join(f"{k} {w}" for k, w in main[:n])
        out += [f"↑↓ move · Enter open · {mid} · ? help · q close", f"↑↓ · Enter · {mid} · ? help · q"]
    return tuple(out) + FOOTS


def fit(options, width: int) -> str:
    """The longest wording that fits the pane (the last one, cut, when none does)."""
    return next((x for x in options if term.width(x) <= width), term.clip(options[-1], width))
CLOSED = "Board closed. `ak cockpit` brings it back."


def ordered(ts: list[dict]) -> list[dict]:
    """In the cockpit's groups: blocked, being worked on, review, queued, parked, done. Inside a group what waits
    for you comes first (in needs order), then P0 first, oldest first."""
    pri = {"P0": 0, "P1": 1, "P2": 2}
    wait = {t["id"]: i for i, t in enumerate(needs.items(ts))}

    def key(t):
        return (_RANK.get(t.get("status"), 7), wait.get(t["id"], len(wait)), pri.get(t.get("priority") or "P1", 1),
                t.get("created", ""), int(t["id"][2:]))
    return sorted(ts, key=key)


def live(ts: list[dict]) -> list[dict]:
    """The rows you can move through: everything not done (done is one line of ids)."""
    return [t for t in ts if t.get("status") != "done"]


def recent_done(ts: list[dict], now: _dt.datetime | None = None, days: int = DONE_DAYS) -> list[dict]:
    """Done tickets finished in the last `days` days (what the cockpit's Done line lists)."""
    now = now or _dt.datetime.now().astimezone()
    out = []
    for t in ts:
        if t.get("status") != "done":
            continue
        try:
            at = _dt.datetime.fromisoformat(t.get("done_at") or t.get("updated") or "")
            at = at if at.tzinfo else at.astimezone()
        except ValueError:
            continue
        if now - at <= _dt.timedelta(days=days):
            out.append(t)
    return out


def who(t: dict) -> str:
    """Who is on a ticket, short: its owner without the project name or its own id ("Developer 2"), else
    its role."""
    owner = term.clean(t.get("owner") or "")
    if not owner:
        return term.clean(t.get("role") or "")
    if "·" in owner:
        owner = re.sub(r"\s*·\s*(" + re.escape(t["id"]) + "|" + re.escape(B.shown(t["id"])) + r")$", "", owner)
    role = (t.get("role") or "").replace("-", " ")
    m = re.search(r"\b" + re.escape(role) + r"\b", owner, re.I) if role else None
    return owner[m.start():] if m and m.start() else owner


def row(t: dict, width: int, now: _dt.datetime | None = None, *, idw: int = 0, colour: bool = False,
        selected: bool = False, owner: str = "") -> str:
    """One ticket in exactly `width` columns: mark, id, title cut with …, then who is on it (when given and the
    title keeps 22 columns), then the age."""
    mark, code = MARKS.get(t.get("status"), ("?", ""))
    sid = t["id"]              # the project's own page: T-12, so more of the title fits
    idw = max(idw, len(sid))
    age = term.age(t.get("updated", ""), now)
    titlew = width - idw - 7                      # mark, space, id, space, title, space, 3-column age
    show_age = titlew >= 6
    if not show_age:
        titlew = width - idw - 3
    right = ""
    if owner:
        room = min(term.width(owner), max(0, titlew - 22 - 2))
        if room >= min(4, term.width(owner)):
            right = "  " + term.clip(owner, room)
            titlew -= term.width(right)
    title = term.pad(term.clip(term.clean(t.get("title", "")), max(0, titlew)), max(0, titlew))
    gap = "›" if selected and not colour else " "
    tail = f" {age:>3}" if show_age else ""
    if not colour:
        return term.clip(f"{mark}{gap}{sid:<{idw}} {title}{right}{tail}", width)
    body = f"{term.paint(mark, code)} {sid:<{idw}} {term.paint(title, '1' if needs.waiting(t) else '')}" \
           f"{term.paint(right, term.DIM)}{term.paint(tail, term.DIM)}"
    return f"\x1b[7m{mark} {sid:<{idw}} {title}{right}{tail}\x1b[0m" if selected else body


TITLE = "YOUR TASKS"
EMPTY = "Nothing yet. Tell the chat what you want, or press n."


def header(ts: list[dict], clock: str, paused: bool = False, extra: str = "", colour: bool = False,
           short: bool = False) -> str:
    """YOUR TASKS, the date and time, PAUSED when paused, then the cost line (when given)."""
    parts = [term.paint(TITLE, "1", colour) + "  " + clock] + \
        ([term.paint("PAUSED", term.LOUD, colour)] if paused else []) + ([extra] if extra else [])
    return " · ".join(parts)


def _head(ts: list[dict], width: int, clock: str, paused: bool, extra: str, colour: bool) -> str:
    """The header that fits: the whole cost line, else just its "$4.20" (a 32-column pane), else no cost;
    the date goes before the time does."""
    usd = re.search(r"\$[\d.,]+", extra)
    short = clock.split()[-1] if clock else clock
    tries = [(clock, extra)] + ([(clock, usd.group(0)), (short, usd.group(0))] if usd else []) + \
        [(clock, ""), (short, "")]
    c, x = next(((c, x) for c, x in tries if term.width(header(ts, c, paused, x)) <= width), tries[-1])
    if term.width(header(ts, c, paused, x)) <= width:
        return header(ts, c, paused, x, colour)
    if paused:                                    # a very narrow pane: PAUSED matters more than the title
        return term.paint(term.clip(f"PAUSED · {short}", width), term.LOUD, colour)
    return term.clip(header(ts, c, paused, x), width)


def body_lines(ts: list[dict], width: int, *, now: _dt.datetime | None = None, sel: int = -1,
               colour: bool = False, inbox: list[str] | None = None, done: list[dict] | None = None,
               waiting_for: str = "the assistant", accepted: list[str] | None = None) -> tuple[list[str], int]:
    """The grouped board under the header: main moves accepted without the owner (`accepted`),
    the inbox items not yet tickets, then each group with its count,
    one row per ticket with who is on it, a blocked ticket's question under it, and done as one line of ids.
    Returns the lines and the index of the selected row (-1 when none)."""
    lines: list[str] = []
    at = -1
    rows = live(ts)
    idw = max([len(t["id"]) for t in rows] or [0])
    if accepted:
        lines.append(term.paint(term.clip(f"Accepted for you ({len(accepted)})", width), "1", colour))
        lines += [term.clip("  " + term.clean(x), width) for x in accepted]
        lines.append(term.paint(term.clip("  seen: ak merge --accept-main", width), term.DIM, colour))
        lines.append("")
    inbox = inbox or []
    if inbox:
        lines.append(term.paint(term.clip(f"Inbox, waiting for {waiting_for} ({len(inbox)})", width), "1", colour))
        lines += [term.clip("  " + term.clean(x), width) for x in inbox]
        lines.append("")
    i = 0
    for label, sts in GROUPS:
        g = [t for t in rows if t.get("status") in sts]
        if not g:
            continue
        lines.append(term.paint(term.clip(f"{label} ({len(g)})", width), "1", colour))
        for t in g:
            if i == sel:
                at = len(lines)
            lines.append(row(t, width, now, idw=idw, colour=colour, selected=i == sel, owner=who(t)))
            if t.get("status") == "blocked":
                q = needs.question(t) or ""
                if q:
                    lines.append(term.paint(term.clip(f"    ↳ {term.clean(q)}", width), term.DIM, colour))
            i += 1
        lines.append("")
    if done:
        ids = " ".join(t["id"] for t in done)
        text = term.clip(f"✓ Done ({len(done)}) {ids}", width)
        lines.append(term.paint(text, MARKS["done"][1], colour))
    while lines and lines[-1] == "":
        lines.pop()
    return lines, at


def frame(ts: list[dict], *, width: int, height: int, now: _dt.datetime | None = None, clock: str = "",
          paused: bool = False, sel: int = -1, colour: bool = False, extra: str = "",
          inbox: list[str] | None = None, waiting_for: str = "the assistant",
          accepted: list[str] | None = None) -> list[str]:
    """The whole pane: at most `height` lines, none wider than `width`. `ts` may hold done tickets: the recent
    ones show as one line of ids, and `sel` counts only the rows above it (see `live`)."""
    ts = ordered(ts)
    done = recent_done(ts, now)
    lines = [_head(ts, width, clock, paused, extra, colour)]
    need = needs.line(ts, width=width)
    if need:
        lines.append(term.paint(need, term.LOUD, colour))
    lines.append("")
    body, at = body_lines(ts, width, now=now, sel=sel, colour=colour, inbox=inbox, done=done,
                          waiting_for=waiting_for, accepted=accepted)
    if not live(ts) and not inbox and not accepted:
        body = [term.clip(x, width) for x in textwrap.wrap(EMPTY, max(8, width))] + ([""] + body if body else [])
        return (lines + body)[:max(0, height - 1)] + [term.paint(fit(["? help · q close"], width), term.DIM, colour)]
    room = max(1, height - len(lines) - 1)
    top = 0 if at < room else at - room + 2      # the chosen row, and the line under it (a blocked question)
    top = max(0, min(top, max(0, len(body) - room)))
    shown = body[top:top + room]
    n = len(live(ts))
    more = "" if len(body) <= room else f"{min(n, sel + 1) if sel >= 0 else 1}/{n} · "
    lines += shown
    lines.append(term.paint(fit([more + x for x in foots()], width), term.DIM, colour))
    return lines[:height]


def detail(t: dict, *, width: int, height: int, top: int = 0, colour: bool = False) -> list[str]:
    """One ticket, wrapped to the pane (wrapping is right here: it is prose), with what you can do last."""
    from agentrykit import board as B
    body: list[str] = []
    ask = needs.question(t) if needs.waiting(t) and t.get("status") == "blocked" else ""
    for raw in ([f"Asks: {ask}", ""] if ask else []) + B.render_ticket(t, local=True).split("\n"):
        text = term.clean(raw)
        body += [term.clip(x, width) for x in textwrap.wrap(text, max(8, width), subsequent_indent="  ")] or [""]
    room = max(1, height - 1)
    top = max(0, min(top, len(body) - room))
    act = {"blocked": "a answer · ", "review": "r review · "}.get(t.get("status"), "") if needs.waiting(t) or \
        t.get("status") == "review" else ""
    keys = " · ".join(f"{palette.key_label(e.key)} {e.short or e.title.split()[0].lower()}"
                      for e in palette.entries("Ticket") if e.key and e.run and e.name not in LEGACY
                      and palette.usable(e, t))
    foot = fit([f"{act}{keys} · ↑↓ scroll · Esc back", f"{act}↑↓ scroll · : more · Esc back",
                f"{act}↑↓ scroll · Esc back", f"{act}Esc back"], width)
    return body[top:top + room] + [term.paint(foot, term.DIM, colour)]


SCREEN_KEYS = [("↑ ↓", "move (also j k)"), ("Enter", "open the ticket"), (": Ctrl-P", "all commands"),
               ("g", "slots, merge queue"),
               ("x", "spare a holder (on slots)"),
               ("f +", "freeze, allow (on slots)"),
               ("v", "plugin panels (Tab next)"), ("?", "this list"), ("q", "close this pane")]


def help_lines(width: int, height: int, top: int = 0, panels: list | None = None) -> list[str]:
    """The `?` overlay: the marks, then every key from the palette registry, scrolled by `top`. `panels`:
    the plugin panels, whose own keys (on the panels view) are listed too."""
    extra = list(SCREEN_KEYS) + [(k, f"{p.title}: {lab} (on panels)") for p in panels or []
                                 for k, (lab, _) in p.actions.items()]
    body = ["Marks"] + [f"  {m} {w}" for m, w in WORDS] + ["", "Closed? `ak cockpit` reopens it", ""] + \
        palette.help_lines(extra)
    body = [term.clip(x, width) for x in body]
    room = max(1, height - 1)
    top = max(0, min(top, len(body) - room))
    foot = "↑↓ scroll · Esc back" if len(body) > room else "Esc back"
    return body[top:top + room] + [term.clip(foot, width)]


def palette_lines(items: list, query: str, sel: int, width: int, height: int, colour: bool = False) -> list[str]:
    """The command palette: what you typed, then the matching actions (key, title, hint), the chosen one marked."""
    lines = [term.clip(f": {query}▏", width)]
    room = max(1, height - 2)
    top = 0 if sel < room else sel - room + 1
    if not items:
        lines.append(term.clip("  nothing matches", width))
    for i, e in enumerate(items[top:top + room], start=top):
        k = palette.key_label(e.key) if e.key else ""
        text = f"{'›' if i == sel else ' '}{k:>2} {e.title}"
        if e.hint and term.width(text) + 3 + term.width(e.hint) <= width:
            text += "  " + term.paint(e.hint, term.DIM, colour)
        text = term.clip(text, width) if not colour else text
        lines.append(f"\x1b[7m{term.clip(text, width)}\x1b[0m" if colour and i == sel else text)
    lines.append(term.paint(fit(["type to filter · ↑↓ pick · Enter run · Esc back", "Enter run · Esc back",
                                 "Esc back"], width), term.DIM, colour))
    return lines[:height]


def slot_lines(info: dict, *, width: int, height: int, sel: int = 0, colour: bool = False) -> list[str]:
    """Who holds each slot kind and who waits, and whether merges are frozen; the selected holder is marked."""
    from agentrykit import slots
    fz = info.get("frozen")
    head = [term.paint(f"Merges FROZEN: {fz}", term.LOUD, colour) if fz else "Merges open"]
    if fz and info.get("allow"):
        head.append(f"  allowed: {' '.join(info['allow'])}")
    body, n = [], 0
    for line in slots.status_lines(info.get("status") or {}):
        if line.startswith("  slot "):
            line = ("›" if n == sel else " ") + line[1:]
            if n == sel and colour:
                line = f"\x1b[7m{line}\x1b[0m"
            n += 1
        body.append(line)
    foot = fit(["x spare · f " + ("open" if fz else "freeze") + " · + allow · Esc back", "x · f · + · Esc", "Esc back"], width)
    room = max(1, height - len(head) - 1)
    return [term.clip(x, width) if "\x1b[7m" not in x else x for x in head + body[:room]] + \
        [term.paint(foot, term.DIM, colour)]


def rules_lines(text: str, *, width: int, height: int, top: int = 0) -> list[str]:
    """The project's rules, wrapped to the pane and scrolled; the foot says how to leave."""
    body: list[str] = []
    for raw in (text or "No rules yet: `ak init` writes .agentrykit/rules.md; M imports more.").split("\n"):
        body += [term.clip(x, width) for x in textwrap.wrap(term.clean(raw), max(8, width),
                                                            subsequent_indent="  ")] or [""]
    room = max(1, height - 1)
    top = max(0, min(top, len(body) - room))
    return body[top:top + room] + [fit(["↑↓ scroll · Esc back", "Esc back"], width)]


def slot_holders(info: dict) -> list[dict]:
    return [dict(h, kind=k) for k, s in (info.get("status") or {}).items() for h in s.get("holders", [])]


_SEQ = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|O.)")


def split_keys(data: str) -> list[str]:
    """What one read returned, as separate keys: an arrow is one key, and a held key or a paste is many."""
    keys, i = [], 0
    while i < len(data):
        m = _SEQ.match(data, i)
        step = m.end() - i if m else 1
        keys.append(data[i:i + step])
        i += step
    return keys


# The pane asks for mouse reports (SGR): with tmux `mouse on`, a wheel turn over a pane that does not would open
# tmux's copy-mode on a view that is redrawn anyway. The wheel scrolls three rows; other clicks are dropped.
MOUSE_ON, MOUSE_OFF = "\x1b[?1000h\x1b[?1006h", "\x1b[?1000l\x1b[?1006l"
_MOUSE = re.compile(r"\x1b\[<(\d+);\d+;\d+[Mm]$")


def wheel_keys(keys: list[str]) -> list[str]:
    out = []
    for k in keys:
        m = _MOUSE.match(k)
        if not m:
            out.append(k)
        elif m.group(1) in ("64", "65") and k.endswith("M"):
            out += ["\x1b[A" if m.group(1) == "64" else "\x1b[B"] * 3
    return out


RESIZE_SETTLE = 0.12   # seconds with no further resize before the pane redraws (a drag sends dozens)


def draw(lines: list[str]) -> str:
    """Rewrite the pane in place: home, each line then erase-to-end-of-line, then erase what is below."""
    return "\x1b[H" + "\r\n".join(x + "\x1b[K" for x in lines) + "\x1b[J"


class View:
    """State and key handling, separate from the terminal so tests drive it."""

    def __init__(self, fetch, size=None, now=None, paused=None, colour: bool = False, extra=None, slots=None,
                 rules=None, panels=None, panel_lines=None, inbox=None, waiting_for: str = "the assistant",
                 accepted=None):
        self.fetch = fetch
        self.inbox = inbox or (lambda: [])
        self.accepted = accepted or (lambda: [])
        self.waiting_for = waiting_for
        self.done: list[dict] = []
        self.rules = rules or (lambda: "")
        self.panels = panels or (lambda: [])
        self.panel_lines = panel_lines or (lambda p, w, h: [])
        self.pi = 0
        self.msg = ""
        self.slots = slots or (lambda: {})
        self.slot_info: dict = {}
        self.slot_sel = 0
        self.size = size or (lambda: tuple(shutil.get_terminal_size((48, 24))))
        self.now = now or (lambda: _dt.datetime.now().astimezone())
        self.paused = paused or (lambda: False)
        self.extra = extra or (lambda: "")
        self.colour = colour
        self.mode = "list"
        self.sel = 0
        self.top = 0
        self._id = ""
        self.query = ""
        self.psel = 0
        self._back = "list"
        self.ts: list[dict] = []
        self.stale = ""
        self.refresh()

    def refresh(self) -> None:
        # read with the board, not per key: a key or a wheel tick only redraws
        self.side = (self.paused(), self.extra(), self.inbox(), self.accepted())
        try:
            got = ordered(self.fetch())
        except Exception as e:                    # a half-written ticket, a bad config: keep the last good view
            self.stale = f"⚠ This screen is stale: refreshing failed at {self.now().strftime('%H:%M')} ({type(e).__name__})"
            return
        self.stale = ""
        self.ts, self.done = live(got), [t for t in got if t.get("status") == "done"]
        ids = [t["id"] for t in self.ts]
        if self._id in ids:                       # the cursor follows its ticket when the order changes
            self.sel = ids.index(self._id)
        self.sel = max(0, min(self.sel, len(self.ts) - 1))
        self._id = ids[self.sel] if ids else ""

    def selected(self) -> dict | None:
        if self.mode == "slots":
            hs = slot_holders(self.slot_info)
            return hs[self.slot_sel] if hs else None
        return self.ts[self.sel] if self.ts else None

    def panel(self):
        ps = self.panels()
        return ps[self.pi % len(ps)] if ps else None

    def matches(self) -> list:
        return palette.search(self.query, self.selected())

    def _go(self, e) -> str | None:
        """Run a registry entry: the view's own (open, help, close) here; the rest is the caller's."""
        if e.run is None:
            return {"view.details": lambda: self.key("\r") if self.mode == "list" else None,
                    "view.help": lambda: self.key("?"), "view.slots": lambda: self.key("g"),
                    "view.rules": lambda: self.key("L"),
                    "view.panels": lambda: self.key("v"),
                    "view.close": lambda: "quit"}.get(e.name, lambda: None)()
        return LEGACY.get(e.name, "palette:" + e.name)

    def _palette_key(self, k: str) -> str | None:
        items = self.matches()
        if k in ("\x1b", "\x03"):
            self.mode = self._back
        elif k in ("\r", "\n"):
            if items:
                e = items[min(self.psel, len(items) - 1)]
                self.mode = self._back
                return self._go(e)
        elif k in ("\x1b[A", "\x1b[B"):
            self.psel = max(0, min(len(items) - 1, self.psel + (1 if k == "\x1b[B" else -1)))
        elif k in ("\x7f", "\x08"):
            self.query, self.psel = self.query[:-1], 0
        elif len(k) == 1 and k >= " ":
            self.query, self.psel = self.query + k, 0
        return None

    def _move(self, d: int) -> None:
        if self.mode in ("detail", "help", "rules"):
            self.top = max(0, self.top + d)
        elif self.mode == "slots":
            n = len(slot_holders(self.slot_info))
            self.slot_sel = max(0, min(n - 1, self.slot_sel + d)) if n else 0
        elif self.mode == "list" and self.ts:
            self.sel = max(0, min(len(self.ts) - 1, self.sel + d))
            self._id = self.ts[self.sel]["id"]

    def key(self, k: str) -> str | None:
        """Handle one key. Returns "quit", or an action for the caller ("settings", "answer", "review", or
        "palette:<entry name>" for any other registry action, "panel:<key>" for a plugin panel's own key)."""
        if self.mode == "palette":
            return self._palette_key(k)
        if self.mode == "panels" and k:
            p = self.panel()
            if p is not None and k in p.actions:
                return f"panel:{k}"
            if k in ("\t", "\x1b[C", "l", "\x1b[D", "h"):
                self.pi, self.msg = self.pi + (-1 if k in ("\x1b[D", "h") else 1), ""
                return None
        what = KEYS.get(k)
        if what in ("down", "up"):
            self._move(1 if what == "down" else -1)
        elif what in ("close", "back"):
            if self.mode != "list":
                self.mode, self.top = "list", 0
            elif what == "close":
                return "quit"
        elif what == "details" and self.mode == "list" and self.ts:
            self.mode, self.top = "detail", 0
        elif what == "help":
            self.mode, self.top = "help", 0
        elif what == "palette":
            self._back = self.mode if self.mode in ("list", "detail") else "list"
            self.mode, self.query, self.psel = "palette", "", 0
        elif what == "settings":
            return "settings"
        elif what == "panels":
            self.mode, self.msg = "panels", ""
        elif what == "slots":
            self.mode, self.slot_sel = "slots", 0
            self.slot_info = self.slots()
        elif what == "rules":
            self.mode, self.top = "rules", 0
        elif what in ("spare", "freeze", "allow") and self.mode == "slots":
            if what != "spare" or self.selected():
                return what
        elif what in ("answer", "review") and self.mode not in ("help", "panels"):
            t = self.selected()
            if t and ((what == "answer" and needs.waiting(t) and t["status"] == "blocked")
                      or (what == "review" and t["status"] == "review")):
                return what
        elif what is None and self.mode in ("list", "detail"):
            e = palette.by_key(k)
            if e and e.run and palette.usable(e, self.selected()):
                return self._go(e)
        return None

    def lines(self) -> list[str]:
        out = self._lines()
        if self.stale and out:                    # in place of the key hints until a refresh works again
            out[-1] = term.paint(term.clip(self.stale, self.size()[0]), term.LOUD, self.colour)
        return out

    def _lines(self) -> list[str]:
        w, h = self.size()
        if self.mode == "help":
            return help_lines(w, h, self.top, self.panels())
        if self.mode == "palette":
            return palette_lines(self.matches(), self.query, self.psel, w, h, self.colour)
        if self.mode == "rules":
            return rules_lines(self.rules(), width=w, height=h, top=self.top)
        if self.mode == "panels":
            return self._panel_frame(w, h)
        if self.mode == "slots":
            self.slot_info = self.slots()
            return slot_lines(self.slot_info, width=w, height=h, sel=self.slot_sel, colour=self.colour)
        t = self.selected()
        if self.mode == "detail" and t:
            return detail(t, width=w, height=h, top=self.top, colour=self.colour)
        return frame(self.ts + self.done, width=w, height=h, now=self.now(),
                     clock=self.now().strftime("%a %d %b %H:%M"), paused=self.side[0], sel=self.sel,
                     colour=self.colour, extra=self.side[1], inbox=self.side[2], waiting_for=self.waiting_for,
                     accepted=self.side[3])

    def _panel_frame(self, w: int, h: int) -> list[str]:
        ps = self.panels()
        if not ps:
            return [term.clip(x, w) for x in ("No panels: no plugin here shows one.", "", "Esc back")][:h]
        p = ps[self.pi % len(ps)]
        names = " · ".join(("[" + x.title + "]") if x is p else x.title for x in ps)
        tail = " · Tab next · Esc back" if len(ps) > 1 else " · Esc back"
        words = [" · ".join(f"{k} {lab}" for k, (lab, _) in p.actions.items()),       # long, then short labels
                 " · ".join(f"{k} {lab.split()[0]}" for k, (lab, _) in p.actions.items()),
                 " · ".join(p.actions)]
        foot = fit([f"{x}{tail}" for x in words if x] + [tail[3:], "Esc back"], w)
        head = [term.clip(names, w)] + ([term.clip(self.msg, w)] if self.msg else [])
        body = self.panel_lines(p, w, max(1, h - len(head) - 1))
        return head + body[:max(0, h - len(head) - 1)] + [term.paint(foot, term.DIM, self.colour)]


class Clipped:
    """A writer that cuts every line at `width` columns, ending it in … like the board's rows, instead of letting
    the terminal wrap it mid-word ("Import into this project" wrapped at 42 columns). Escape sequences take
    no column; the last column waits for the next character to know whether the line goes on."""

    def __init__(self, inner, width: int):
        self.inner, self.w = inner, max(1, width)
        self.col, self.esc, self.held, self.cut = 0, "", "", False

    def write(self, s: str) -> int:
        buf = []
        for c in s:
            if self.esc:
                self.esc += c
                if (len(self.esc) == 2 and c != "[") or (len(self.esc) > 2 and "@" <= c <= "~"):
                    if self.held:                  # a colour after the held column keeps its place behind it
                        self.held += self.esc
                    else:
                        buf.append(self.esc)
                    if c in "HfJ":                 # cursor home or a clear: the line starts again
                        self.col = 0
                    self.esc = ""
                continue
            if c == "\x1b":
                self.esc = c
            elif c in "\r\n":
                buf.append(self.held + c)
                self.col, self.held, self.cut = 0, "", False
            elif self.cut:
                continue
            elif self.held:                        # more after the last column: the line was too long
                buf.append("…" + self.held[1:])        # the held character's colour codes still apply
                self.held, self.cut = "", True
            elif self.col + term._cw(c) > self.w - 1 and self.col + term._cw(c) <= self.w:
                self.held = c
                self.col += term._cw(c)
            elif self.col + term._cw(c) > self.w:
                self.cut = True
            else:
                buf.append(c)
                self.col += term._cw(c)
        self.inner.write("".join(buf))
        return len(s)

    def flush(self) -> None:
        if self.held:                              # a prompt waits on this line: show its last character
            self.inner.write(self.held)
            self.held, self.cut = "", True
        self.inner.flush()

    def __getattr__(self, name):                   # fileno, isatty, encoding: the terminal's own
        return getattr(self.inner, name)


@contextlib.contextmanager
def clipped(out):
    """`out` and sys.stdout cut at the pane's width while a menu or a prompt runs in place."""
    w = shutil.get_terminal_size((80, 24)).columns
    old = sys.stdout
    c = Clipped(out, w)
    sys.stdout = c if out is old else Clipped(old, w)
    try:
        yield c
    finally:
        c.flush()
        sys.stdout.flush()
        sys.stdout = old


class PaneGuard:
    """The pane's tmux side, ONE tmux call per tick: drop its scrollback after a new frame (a live pane keeps none),
    and let it out of copy-mode after `limit` seconds in it with nothing moved (a wheel or a stray key
    there froze the board on its last frame; in copy-mode the board's own keys never reach it)."""

    FMT = "#{pane_in_mode} #{scroll_position} #{copy_cursor_x} #{copy_cursor_y}"

    def __init__(self, pane: str, run=None, clock=time.monotonic, limit: float = 60.0):
        self.pane, self.clock, self.limit = pane, clock, limit
        self.run = run or self._tmux
        self.sig, self.since = None, 0.0

    @staticmethod
    def _tmux(argv: list[str]) -> str:
        import subprocess
        return subprocess.run(["tmux", "-u", *argv], capture_output=True, text=True, check=False).stdout

    def tick(self, scrub: bool) -> bool:
        """True when it took the pane out of copy-mode."""
        p = self.pane
        argv = ["if-shell", "-F", "-t", p, "#{?pane_in_mode,,1}", f"clear-history -t {p}", ";"] if scrub else []
        sig = self.run(argv + ["display-message", "-p", "-t", p, self.FMT]).strip()
        if not sig.startswith("1"):
            self.sig = None
            return False
        now = self.clock()
        if sig != self.sig:                       # entered, or someone is scrolling: start the count again
            self.sig, self.since = sig, now
            return False
        if now - self.since < self.limit:
            return False
        self.run(["send-keys", "-X", "-t", p, "cancel"])
        self.sig = None
        return True


def when_changed(fetch, dirs, *, clock=time.monotonic, at_most: float = 30.0):
    """`fetch`, run again only when a ticket was written. The kit replaces a ticket's file, which changes its
    folder's time: one look per folder instead of reading every ticket. A file edited in place shows after `at_most` s."""
    last: dict = {"sig": None, "at": 0.0, "got": []}

    def again():
        try:
            sig = [os.stat(d).st_mtime_ns for d in dirs]
        except OSError:
            sig = None
        now = clock()
        if sig is None or sig != last["sig"] or now - last["at"] >= at_most:
            last.update(got=fetch(), sig=sig, at=now)     # a failed read raises and is tried again
        return list(last["got"])
    return again


def in_sight(run=None) -> bool:
    """Somebody can see this pane: its window is the current one of a session with a terminal on it. True when
    tmux does not say."""
    pane = os.environ.get("TMUX_PANE")
    if not pane:
        return True
    try:
        said = (run or PaneGuard._tmux)(["display-message", "-p", "-t", pane, "#{window_active} #{session_attached}"]).split()
    except OSError:
        return True
    return len(said) != 2 or (said[0] == "1" and said[1] != "0")


GUARD_SEC = 15.0        # an unchanged board looks at its pane's copy mode this often


def loop(view: View, every: float, out, read_key, on_action=None, guard: PaneGuard | None = None,
         clock=time.monotonic) -> int:
    """Draw, wait up to `every` seconds for a key, repeat. q or Ctrl-C ends it without a traceback. The board is
    read again only every `every` seconds and after an action: a key redraws from the copy it has."""
    size, prev, fetched, guarded = None, None, None, None
    live = getattr(out, "isatty", lambda: False)()   # a test's buffer is not a tmux pane
    pane = os.environ.get("TMUX_PANE")
    guard = (guard or (PaneGuard(pane) if pane else None)) if live else None
    try:
        while True:
            due = fetched is None or clock() - fetched >= every
            if due:
                view.refresh()
                fetched = clock()
            now = view.size()
            text = draw(view.lines())
            changed = now != size or text != prev
            if changed:                          # a full clear on the first frame, a resize and
                out.write((term.CLEAR if now != size else "") + text)   # after another screen; no stale scrollback
                out.flush()
            if guard and (changed or due and (guarded is None or clock() - guarded >= GUARD_SEC)):
                guard.tick(scrub=changed)        # at most one tmux call a frame, none for a key that changed nothing
                guarded = clock()
            size, prev = now, text
            act = view.key(read_key(every))
            if act == "quit":
                break
            if act and on_action:
                on_action(act, view.selected())
                size = prev = fetched = None     # the other screen wrote here: read again, redraw from a clean pane
    except KeyboardInterrupt:
        pass
    out.write(term.CLEAR + CLOSED + "\n")
    out.flush()
    if guard:
        guard.tick(scrub=True)
    return 0


def plain(ts: list[dict], out, now: _dt.datetime | None = None, clock: str = "") -> None:
    """No terminal (a pipe, a log): the same rows as text, no escape codes, whole width."""
    now = now or _dt.datetime.now().astimezone()
    out.write("\n".join(frame(ts, width=200, height=10 ** 6, now=now, clock=clock or now.strftime("%H:%M"))[:-1]) + "\n")
    out.flush()


def _code_now() -> str:
    from agentrykit import watcher
    try:
        return watcher.kit_head()
    except Exception:  # noqa: BLE001 - not known: the pane stays as it is
        return ""


def _code_newer(started: str, said: dict) -> bool:
    """The watchers' own check (the new code must import); quiet, a line would land in the picture."""
    import io
    from agentrykit import watcher
    try:
        with contextlib.redirect_stderr(io.StringIO()):
            return watcher.restart_due(started, None, said)
    except Exception:  # noqa: BLE001 - the pane goes on
        return False


def _scrolled_up() -> bool:
    """Somebody reads or copies in this pane with tmux's own scrolling."""
    import subprocess
    pane = os.environ.get("TMUX_PANE")
    if not pane:
        return False
    try:
        return subprocess.run(["tmux", "-u", "display-message", "-p", "-t", pane, "#{pane_in_mode}"], capture_output=True, text=True,
                              timeout=5).stdout.strip() != "0"
    except (OSError, subprocess.SubprocessError):
        return True


RENEW_EVERY, RENEW_IDLE = 60, 180      # s: how often a pane looks for new code, and how long nobody has touched it


class _Keys:
    """The terminal in cbreak mode with the cursor hidden; restored on exit, and around `cooked()`. With
    `renew` (says whether the view is at rest: not scrolled, nothing open or picked) the program starts itself again,
    in its pane, once the kit's code is newer and no key was pressed for RENEW_IDLE."""
    renew = None
    settle = RESIZE_SETTLE
    split = staticmethod(lambda data: wheel_keys(split_keys(data)))

    def __init__(self, out, renew=None):
        self.out = out
        self.fd = sys.stdin.fileno()
        self.renew = renew
        self.touched = self.looked = time.monotonic()
        self.code, self.said = _code_now() if renew else "", {}
        self.old = None
        self.wake = None
        self._pending: list[str] = []              # keys read ahead (a paste, a held key) not yet handed out
        self.resized = False                       # set when a resize woke `read`; the caller clears it

    def __enter__(self):
        import signal
        import termios
        import tty
        self.old = termios.tcgetattr(self.fd)
        tty.setcbreak(self.fd)
        self.out.write("\x1b[?25l" + MOUSE_ON)
        r, w = os.pipe()                           # a resize wakes the wait, so the pane redraws at once
        os.set_blocking(w, False)
        self.wake = (r, w, signal.set_wakeup_fd(w, warn_on_full_buffer=False),
                     signal.signal(signal.SIGWINCH, lambda *_: None))
        return self

    def __exit__(self, *exc):
        import signal
        import termios
        r, w, old_fd, old_handler = self.wake
        signal.signal(signal.SIGWINCH, old_handler)
        signal.set_wakeup_fd(old_fd)
        os.close(r)
        os.close(w)
        termios.tcsetattr(self.fd, termios.TCSADRAIN, self.old)
        self.out.write(MOUSE_OFF + "\x1b[?25h")
        self.out.flush()

    def read(self, seconds: float) -> str:
        import select
        if self._pending:
            return self._pending.pop(0)
        ready, _, _ = select.select([self.fd, self.wake[0]], [], [], seconds)
        if self.wake[0] in ready:
            os.read(self.wake[0], 64)
            while select.select([self.wake[0]], [], [], self.settle)[0]:   # a drag: wait until it settles
                os.read(self.wake[0], 64)
            self.resized = True
            ready, _, _ = select.select([self.fd], [], [], 0)
        now = time.monotonic()
        if self.fd not in ready:
            if self.renew and now - self.looked >= RENEW_EVERY and now - self.touched >= RENEW_IDLE:
                self.looked = now
                if self.renew() and _code_newer(self.code, self.said) and not _scrolled_up():
                    self.__exit__()
                    os.execv(sys.executable, [sys.executable, *sys.orig_argv[1:]])
            return ""
        text = os.read(self.fd, 256).decode(errors="ignore")
        if not text.startswith("\x1b]11;"):     # the terminal's answer about its colours, every few seconds: nobody's hand
            self.touched = now
        self._pending = self.split(text)
        return self._pending.pop(0) if self._pending else ""

    def cooked(self):
        """Hand the terminal back for a prompt or another screen, then take it again."""
        import contextlib
        import termios
        import tty

        @contextlib.contextmanager
        def cm():
            termios.tcsetattr(self.fd, termios.TCSADRAIN, self.old)
            self.out.write(MOUSE_OFF + "\x1b[H\x1b[J\x1b[?25h")
            self.out.flush()
            try:
                yield
            finally:
                tty.setcbreak(self.fd)
                self.out.write("\x1b[?25l" + MOUSE_ON)
        return cm()


def slot_action(root, act: str, holder: dict | None, ask, out=None) -> str:
    """What x, f and + do on the slots view (prompts through `ask`, so tests drive it). Returns the result line."""
    from agentrykit import merge, slots
    if act == "spare" and holder:
        on = not holder.get("spared")
        slots.set_spare(root, int(holder["pid"]), on, f"from the cockpit ({holder.get('label', '')})"[:80])
        msg = f"pid {holder['pid']} " + ("spared: never stopped for holding long" if on else "no longer spared")
    elif act == "freeze":
        if merge.is_frozen(root):
            if ask("Open merges again? [y/N] ").strip().lower() != "y":
                return ""
            merge.frozen_file(root).unlink(missing_ok=True)
            from agentrykit._ccommon import log_event
            log_event(root, "unfreeze")
            msg = "merges open"
        else:
            reason = ask("Freeze merges. Reason (Enter = none): ").strip()
            allow = ask("Branches or tickets still allowed, space-separated (Enter = none): ").split()
            merge.freeze(root, reason, allow)
            from agentrykit._ccommon import log_event
            log_event(root, "freeze", reason=reason, allow=allow)
            msg = "merges frozen" + (f"; allowed: {' '.join(allow)}" if allow else "")
    elif act == "allow":
        if not merge.is_frozen(root):
            msg = "merges are open; f freezes them"
        else:
            name = ask("Allow which branch or ticket while frozen? (-name removes it) ").strip()
            if not name:
                return ""
            names = merge.set_allowed(root, name.lstrip("-"), not name.startswith("-"))
            msg = f"allowed while frozen: {' '.join(names) or 'none'}"
    else:
        return ""
    if out:
        out.write(msg + "\n")
        out.flush()
    return msg


def run_entry(name: str, t: dict | None, root, board, out, ask=None) -> str:
    """Run one registry action in a normal terminal (the caller has handed it back): prompts, then one message."""
    from agentrykit import answer
    e = palette.get(name)
    if not e or not e.run:
        return ""

    def say(m: str) -> None:
        out.write(m + "\n")
        out.flush()
    if board is None:
        board = B.board_for(root) if root else B.Board()
    if t:
        try:
            t = board.get(t["id"])                # fresh: it may have moved since the last redraw
        except Exception:  # noqa: BLE001 - gone: the action says so itself
            pass
    if e.ticket and not t:
        return "Pick a ticket first."
    ctx = palette.Context(root, board, t, ask or answer._input, say)
    if e.title and not e.name.startswith("settings."):
        say(f"{e.title}" + (f" · {B.shown(t['id'])} {term.clean(t.get('title', ''))[:60]}" if t and e.ticket else ""))
    msg = e.run(ctx)
    msg = msg if isinstance(msg, str) else ""
    if msg:
        say(msg)
    return msg


def accepted_lines(root) -> list[str]:
    """One line per main move accepted without the owner and not yet seen (ownerstate.accepted)."""
    if not root:
        return []
    try:
        from agentrykit import ownerstate
        rows = ownerstate.accepted(root)
    except Exception:  # noqa: BLE001 - an unreadable list hides it, the pane keeps running
        return []
    return [f"{e.get('at', '')[11:16]} {e.get('by', '?')}: "
            + (f"approved {', '.join(e.get('commands') or [])}" if e.get("kind") == "trust_approved" else
               f"merged {e.get('ticket', '?')} ({', '.join(e.get('paths') or []) or 'waited for you'})"
               if e.get("kind") == "merge_47" else
               f"{str(e.get('old', ''))[:9]}..{str(e.get('new', ''))[:9]}, "
               f"{e.get('count', 0)} commit(s) by {', '.join(e.get('authors') or []) or 'nobody'}")
            for e in rows[-5:]]


def waiting_for(root) -> str:
    """Who turns an inbox item into a ticket: the assistant, or the lead when that is the top chat."""
    if not root:
        return "the assistant"
    try:
        from agentrykit import board as B, roles as R
        return "the assistant" if R.top_role(B.kit_config(root)) == "assistant" else "the Manager"
    except Exception:  # noqa: BLE001 - no readable config: the usual wording
        return "the assistant"


def run(fetch, every: float, root=None, out=None, extra=None, board=None) -> int:
    """The pane in this terminal until q or Ctrl-C; plain frames when there is no terminal."""
    out = out or sys.stdout
    if not (sys.stdin.isatty() and out.isatty()) or os.environ.get("TERM") == "dumb":
        try:
            while True:
                plain(fetch(), out)
                time.sleep(every)
        except KeyboardInterrupt:
            return 0

    def paused() -> bool:
        from agentrykit import stop
        return stop.is_paused(root)

    def slot_info() -> dict:
        from agentrykit import merge, slots
        try:
            return {"status": slots.status(root), "frozen": merge.is_frozen(root), "allow": merge.frozen_allow(root)}
        except Exception as e:  # noqa: BLE001 - a broken config shows as a line, the pane keeps running
            return {"frozen": None, "status": {}, "error": str(e)}

    def rules() -> str:
        from pathlib import Path
        from agentrykit import kit_import
        return "\n".join(f"==> {p.relative_to(Path(root))}\n{p.read_text(errors='replace')}"
                         for p in kit_import.rules_files(Path(root))) if root else ""

    from agentrykit import plugin_api as PA

    def panels() -> list:
        try:
            return PA.panels(root) if root else []
        except Exception:  # noqa: BLE001 - a broken plugin shows no panel, the pane keeps running
            return []
    _PANELS[:] = [panels]

    def inbox_open() -> list[str]:
        from agentrykit import inbox
        try:
            return [i.get("text", "") for i in inbox.Inbox(board).open_items()] if board is not None else []
        except Exception:  # noqa: BLE001 - a bad inbox line hides the inbox, the pane keeps running
            return []
    view = View(fetch, paused=paused, colour=term.colour_on(out), extra=extra, slots=slot_info, rules=rules,
                panels=panels, panel_lines=lambda p, w, h: PA.panel_lines(root, p, w, h), inbox=inbox_open,
                waiting_for=waiting_for(root), accepted=lambda: accepted_lines(root))
    term.mark_view()
    with _Keys(out, renew=lambda: view.mode == "list" and not view.sel and not view.top) as keys:
        def on_action(act: str, t: dict | None) -> None:
            with keys.cooked():
                try:
                    if act.startswith("panel:"):
                        p = view.panel()
                        if p is not None:
                            out.write("\x1b[H\x1b[J")
                            out.flush()
                            view.msg = PA.panel_action(root, p, act[6:])
                    elif act == "settings":
                        if not kit_popup(["settings"], "Settings", root):
                            from agentrykit import settings
                            settings.open_screen(root)
                    elif act in ("spare", "freeze", "allow"):
                        with clipped(out) as o:
                            slot_action(root, act, t, input, o)
                        time.sleep(1.0)
                    elif act.startswith("palette:"):
                        with clipped(out) as o:
                            shown = run_entry(act.split(":", 1)[1], t, root, board, o)
                        if shown:
                            time.sleep(1.5)
                    elif t:
                        from agentrykit import answer
                        (answer.answer_here if act == "answer" else answer.review_here)(root, t["id"])
                        time.sleep(1.5)
                except KeyboardInterrupt:
                    pass
                except Exception as e:  # noqa: BLE001 - the board keeps running whatever the other screen hit
                    out.write(f"{act}: {e}\n")
                    out.flush()
                    time.sleep(2)
        return loop(view, every, out, keys.read, on_action)


# ---------------------------------------------------------------- the board pane's own registry entries
def _act(name: str):
    def run(ctx):
        from agentrykit import answer
        return answer.run_action(ctx, getattr(answer, name))
    return run


def _answer(ctx):
    from agentrykit import answer
    answer.answer_here(ctx.root, ctx.ticket["id"])


def _review(ctx):
    from agentrykit import answer
    answer.review_here(ctx.root, ctx.ticket["id"])


def _import(ctx):
    from agentrykit.importers import board_json
    from pathlib import Path
    board_json.tui_menu(ctx.root, ask=ctx.ask, say=ctx.say, state=Path(ctx.board.dir).parent)
    return ""


def _channel(ctx):
    import sys
    from agentrykit import channel
    channel.open_screen(ctx.root, sys.stdout)
    return ""


def _kit_import(ctx):
    from pathlib import Path
    from agentrykit import kit_import
    if ctx.root:
        kit_import.open_screen(Path(ctx.root), ask=ctx.ask)
    return ""


def _watchdogs(ctx):
    from pathlib import Path
    from agentrykit import watchdogs
    watchdogs.open_screen(Path(ctx.root) if ctx.root else None)
    return ""


def _status_tab(ctx):
    from agentrykit import launch as L
    if not os.environ.get("TMUX"):
        return "the Status tab lives in the cockpit (ak cockpit); here: ak statustab --once"
    L.tmux("select-window", "-t", f":{L.STATUS_WINDOW}", check=False)
    return ""


def _share(ctx):
    from agentrykit import teamfile
    return teamfile.palette_run(ctx)


def kit_popup(args: list[str], title: str, root=None) -> bool:
    """`ak <args>` in a tmux popup over most of the window, never squashed into this narrow pane.
    False outside tmux (or already in a popup): the caller opens it in place."""
    from agentrykit import launch as L
    argv = ["env", f"PYTHONPATH={L._kit_pythonpath()}", sys.executable, "-m", "agentrykit", *args]
    return term.popup(argv, title, cwd=root)


def _settings(ctx):
    if kit_popup(["settings"], "Settings", ctx.root):
        return ""
    from agentrykit import settings
    settings.open_screen(ctx.root)


def _section(sid: str, label: str):
    def run(ctx):
        import curses
        if kit_popup(["settings", "open", "--section", sid], f"Settings · {label}", ctx.root):
            return ""
        from agentrykit import settings as S
        model = S.Settings(ctx.root)
        if not any(x[0] == sid for x in model.sections()):
            return f"{label}: not here (outside a project only Home is)"
        if ctx.root:
            model.cfg()
        curses.wrapper(lambda scr: S.Screen(scr, model).section(sid, f"{S.TITLE} · {label}"))
        return ""
    return run


def _settings_entries() -> list:
    from agentrykit import settings as S
    return [palette.Entry(f"settings.{sid}", f"Settings: {label}", group="Settings", hint=hint,
                          run=_section(sid, label)) for sid, label, hint in S.SECTIONS]


_PANELS: list = []                                 # the running pane's panel source (run() sets it)


def _panel_entries() -> list:
    """Every plugin panel action as a palette entry ("Deploys: arm/disarm"), so `:` finds them too."""
    from agentrykit import plugin_api as PA
    out = []
    for p in (_PANELS[0]() if _PANELS else []):
        for k, (lab, _) in p.actions.items():
            out.append(palette.Entry(f"panel.{p.plugin}.{p.title}.{k}", f"{p.title}: {lab}", group="View",
                                     hint=f"{p.plugin} plugin; {k} on the panels view (v)", help=False,
                                     run=lambda c, p=p, k=k: PA.panel_action(c.root, p, k)))
    return out


def _blocked(t):
    return bool(t) and t["status"] == "blocked" and needs.waiting(t)


def _not_done(t):
    return bool(t) and t["status"] != "done"


def _human(t):
    return bool(t) and bool((t.get("claim") or {}).get("human"))


def _restart_top(ctx) -> str:
    if ctx.root is None:
        return "Restart Assistant: open a project first"
    from agentrykit import board as B
    from agentrykit import cockpit as CK
    return CK.restart_top(ctx.root, B.kit_config(ctx.root))


def _reap():
    from agentrykit import reap
    return reap


def _sweep():
    from agentrykit import sweep
    return sweep


BUILTIN = [
    palette.Entry("view.details", "Open the ticket", key="\r", group="View", ticket=True, help=False),
    palette.Entry("view.palette", "Command palette", key=":", group="View", foot=2, short="commands", help=False,
                  when=lambda t: False),
    palette.Entry("view.help", "All keys", key="?", group="View", help=False),
    palette.Entry("view.close", "Close this pane", key="q", group="View", help=False),
    palette.Entry("view.slots", "Slots and merge queue", key="g", group="View", help=False,
                  hint="who holds a slot, who waits; x spare, f freeze, + allow"),
    palette.Entry("view.panels", "Plugin panels", key="v", group="View", help=False,
                  hint="what plugins show; Tab next panel"),
    palette.Entry("gate.freeze", "Freeze or open merges", group="Board", hint="a release window; f on the slots view",
                  run=lambda c: slot_action(c.root, "freeze", None, c.ask)),
    palette.Entry("gate.allow", "Allow a branch while frozen", group="Board", hint="-name removes it",
                  run=lambda c: slot_action(c.root, "allow", None, c.ask)),
    palette.Entry("ticket.add", "Add a ticket", key="n", group="Board", foot=1, short="new",
                  hint="role, priority, title, scope", run=_act("act_add")),
    palette.Entry("ticket.answer", "Answer (blocked)", key="a", group="Ticket", ticket=True, when=_blocked,
                  run=_answer),
    palette.Entry("ticket.review", "Review: diff, approve", key="r", group="Ticket", ticket=True,
                  when=lambda t: bool(t) and t["status"] == "review", run=_review),
    palette.Entry("ticket.note", "Add a note", key="c", group="Ticket", ticket=True, foot=3, short="note",
                  run=_act("act_note")),
    palette.Entry("ticket.status", "Set the status", key="t", group="Ticket", ticket=True, short="status",
                  run=_act("act_status")),
    palette.Entry("ticket.block", "Block (with a question)", key="b", group="Ticket", ticket=True, short="block",
                  when=lambda t: bool(t) and t["status"] != "blocked", run=_act("act_block")),
    palette.Entry("ticket.park", "Park (until a condition)", key="p", group="Ticket", ticket=True, short="park",
                  when=lambda t: bool(t) and t["status"] != "parked", run=_act("act_park")),
    palette.Entry("ticket.requeue", "Requeue (back in queue)", key="u", group="Ticket", ticket=True,
                  short="requeue", when=_not_done, run=_act("act_requeue")),
    palette.Entry("ticket.take", "Take it over yourself", key="T", group="Ticket", ticket=True, short="take",
                  when=lambda t: _not_done(t) and not _human(t), run=_act("act_take")),
    palette.Entry("ticket.release", "Release (give it back)", key="R", group="Ticket", ticket=True,
                  short="release", when=_human, run=_act("act_release")),
    palette.Entry("inbox.add", "Inbox: jot something", key="i", group="Inbox", hint="not a ticket yet",
                  run=_act("act_inbox_add")),
    palette.Entry("inbox.route", "Inbox: route to a ticket", key="I", group="Inbox",
                  hint="an existing ticket (KEY-n) or a new one", run=_act("act_inbox_route")),
    palette.Entry("import.board", "Import / verify / export a board", group="Board",
                  hint="copy another tool's JSON board in, no-loss table", run=_import),
    palette.Entry("view.rules", "Rules (rules.md + imported)", key="L", group="View",
                  hint="the project's rules and every imported rules file"),
    palette.Entry("import.kit", "Import roles, rules or caps", key="M", group="Board",
                  hint="agent files + briefs, rules files, a caps file; dry run first", run=_kit_import),
    palette.Entry("view.channel", "Team channel", key="m", group="Board", short="channel",
                  hint="messages: read, search, post, import", run=_channel),
    palette.Entry("view.watchdogs", "Watchdogs", key="W", group="View", short="watchdogs",
                  hint="memory, disk, test browsers, site watch, crash recovery, idle work, usage; run one now",
                  run=_watchdogs),
    palette.Entry("view.status", "Status tab (usage, chats, machine)", key="S", group="View", short="status",
                  hint="how much Claude is left, chats by role, tickets, load, gate queue; also Alt+2",
                  run=_status_tab),
    palette.Entry("settings.open", "Settings", key="s", group="Settings", run=_settings),
    palette.Entry("share.write", "Share setup (AGENTRYKIT.md)", group="Settings",
                  hint="write the team's shared file; .agentrykit/ stays local", run=_share),
    # the watcher's reap and sweep duties, by hand (palette and ? only; no key)
    palette.Entry("reap.dry", "Idle chats: what would close", group="Board", hint="dry run of the reaper",
                  run=lambda c: _reap().palette_run(c, True)),
    palette.Entry("reap.now", "Idle chats: close them now", group="Board",
                  hint="closes idle worker chats, requeues their tickets", run=lambda c: _reap().palette_run(c, False)),
    palette.Entry("reap.toggle", "Idle chats: auto-close on/off", group="Settings", hint="reap.enabled",
                  run=lambda c: _reap().palette_toggle(c, "reap.enabled", "Auto-close idle chats")),
    palette.Entry("sweep.dry", "Board sweep: dry run", group="Board", hint="moves it would make + drift",
                  run=lambda c: _sweep().palette_run(c, True)),
    palette.Entry("sweep.now", "Board sweep: run now", group="Board",
                  hint="commit on main -> review, live tag -> done; drift report", run=lambda c: _sweep().palette_run(c, False)),
    palette.Entry("sweep.drift", "Board sweep: drift report", group="Board", hint="the last sweep's report",
                  run=lambda c: _sweep().palette_drift(c)),
    palette.Entry("sweep.live", "Board sweep: set the live release", group="Board", hint="the tag live in the store",
                  run=lambda c: _sweep().palette_live(c)),
    palette.Entry("sweep.toggle", "Board sweep: auto on/off", group="Settings", hint="sweep.enabled",
                  run=lambda c: _reap().palette_toggle(c, "sweep.enabled", "Board sweep")),
    palette.Entry("top.restart", "Restart Assistant", group="Board",
                  hint="the top chat: stopped and started again in its own tab, same chat", run=_restart_top),
]
for _e in BUILTIN + logins.get().palette(_section):
    palette.register(_e, replace=True)
palette.provide(_settings_entries)
palette.provide(_panel_entries)
