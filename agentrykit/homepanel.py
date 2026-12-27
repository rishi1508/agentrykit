"""Home's side pane: what needs the owner, what is happening, how much Claude is left, how busy the
computer is.

`gather()` reads what the kit already knows (boards, allot.json), `render()` lays it out for any width and height,
`run()` keeps it live. No model call, no ids, codes or paths on screen. Colour only repeats what a word or a sign
already says. A click on a line, or ↑ ↓ and Enter, opens that project's tab (the Claude part: the status tab); it
only switches tabs, it never types into a chat.
"""
from __future__ import annotations

import datetime as _dt
import json
import re
import shutil
import sys
import time
from pathlib import Path

from agentrykit import term

LOW, VERY_LOW = 25, 10          # % left
WIDE, NARROW, TINY = 72, 32, 20
WORKING, WAITING, BROKEN = "working", "waiting", "broken"
SIGN = {WORKING: ("●", "green"), WAITING: ("○", "dim"), BROKEN: ("✗", "red")}
BOLD = "bold"
# Text at 4.5:1 or more on every common background of its kind (tests/test_homepanel.py measures it). No one colour
# manages both black and white, so the pane asks the terminal which it has; until it answers, no colour at all.
PALETTE = {"dark": {"green": "38;5;114", "amber": "38;5;215", "red": "38;5;217", "accent": "38;5;117",
                    "dim": "38;5;250", "track": "38;5;242", BOLD: "1", "pick": "7"},
           "light": {"green": "38;5;22", "amber": "38;5;94", "red": "38;5;124", "accent": "38;5;25",
                     "dim": "38;5;240", "track": "38;5;249", BOLD: "1", "pick": "7"},
           "": {BOLD: "1", "pick": "7"}}
STATUS = "status"               # the Claude part's target: the status tab


# ---------------------------------------------------------------- words
def plain(title: str) -> str:
    """A ticket's title as a person would say it: no ids, priorities, brackets or paths, and only its first clause."""
    s = term.clean(title)
    s = re.sub(r"\([^()]*\)|`", " ", s)
    s = re.sub(r"^\s*(?:P[0-3]\b|fix:|feat:|needs you:)\s*:?\s*", "", s, flags=re.I)
    s = re.sub(r"\b[A-Z][A-Z0-9]*-\d+\b:?", " ", s)
    s = re.sub(r"\s+", " ", s).strip(" :;,-")
    m = re.match(r"(.{10,}?\w)(?:[:;,.] | [-–—>]+ )", s)
    s = m[1] if m and " " in m[1] else s
    return s[:1].upper() + s[1:]


_JARGON = re.compile(r"[`/\\=<>{}\[\]_#]|--|\bak \b|\b[A-Z][A-Z0-9]*-\d+|\b(?=\w*\d)[0-9a-f]{7,40}\b|\.\w+\b"
                     r"|\b(?:branch|commit|rebased?|sha|worktree)\b", re.I)
_DO = re.compile(r"(?:please )?(?:add|agree|allow|answer|approve|check|choose|confirm|connect|decide|give|install|join|"
                 r"log|look|open|pay|pick|read|renew|reply|review|say|send|share|sign|start|tell|test|try|turn|unlock|"
                 r"update|upload)\b", re.I)


def todo(t: dict, project: str) -> tuple[str, bool]:
    """(what the owner has to do, in words a stranger gets; True when it names the project itself).

    The first sentence of the ticket's `ask` when it is one a person can follow; a ticket's title never is."""
    s = re.sub(r"\s+", " ", term.clean(str(t.get("ask") or ""))).strip()
    s = re.sub(r"^needs you:\s*", "", re.split(r"(?<=[.?!])\s", s)[0], flags=re.I).rstrip(".")
    if s and len(s) <= 90 and _DO.match(s) and not _JARGON.search(s.replace(project, "")):
        return s[:1].upper() + s[1:], project.lower() in s.lower()
    return (f"Approve a change in {project}" if t.get("status") == "review" else f"Answer a question in {project}"), True


def fit(s: str, n: int) -> str:
    """`s` in at most n columns, shortened between words with "…"."""
    if term.width(s) <= n:
        return s
    out = ""
    for w in s.split(" "):
        nxt = f"{out} {w}" if out else w
        if term.width(nxt) > n - 1:
            break
        out = nxt
    return out.rstrip(" ,:;-") + "…" if out else term.clip(s, n)


def wrap(s: str, n: int, rows: int) -> list[str]:
    """`s` over at most `rows` lines of n columns; only the last one may end in "…"."""
    out = []
    while s and len(out) < rows - 1 and term.width(s) > n:
        head = fit(s, n + 1).rstrip("…")
        if not s.startswith(head + " "):
            break
        out.append(head)
        s = s[len(head):].strip()
    return out + [fit(s, n)] if s else out


def clock(t: _dt.datetime, now: _dt.datetime) -> str:
    return t.strftime("%H:%M") if t.date() == now.date() else t.strftime("%a %H:%M") if (t - now).days < 6 \
        else f"{t.day} {t.strftime('%b')}"


def day_part(t: _dt.datetime, now: _dt.datetime) -> str:
    if t - now < _dt.timedelta(hours=5):
        return t.strftime("%H:%M")
    part = "morning" if 4 <= t.hour < 12 else "afternoon" if 12 <= t.hour < 17 else "evening" if 17 <= t.hour < 22 else "night"
    day = t.strftime("%a") if t.date() != now.date() else "this"
    return "tonight" if day == "this" and part == "night" else f"{day} {part}"


# ---------------------------------------------------------------- data
def _num(v) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _time(iso, now):
    try:
        return _dt.datetime.fromisoformat(str(iso)).astimezone(now.tzinfo)
    except ValueError:
        return None


def windows(allot: dict | None, now: _dt.datetime) -> list[dict]:
    """The login in use: [{name, left, back, unread, burn}]; left None = not known now."""
    usage = (allot or {}).get("usage") or {}
    from agentrykit import logins
    read = [a for a in usage.get(logins.get().readings_key) or [] if isinstance(a, dict)]
    src = next((a for a in read if f"({a.get('dir')})" in str(usage.get("source") or "")), {})
    written = _time((allot or {}).get("at"), now)
    age = _num(src.get("read_min_ago"))
    read_at = written - _dt.timedelta(minutes=age or 0) if written else None
    old = src.get("stale") is True or bool(read_at and now - read_at > _dt.timedelta(minutes=45))
    out = []
    for w in usage.get("windows") or []:
        name = {"five_hour": "5 hours", "week": "Week"}.get(w.get("name")) if isinstance(w, dict) else None
        used = _num(w.get("used_pct")) if name else None
        if used is None:
            continue
        back = _time(w.get("resets_at"), now)
        known = not old and not (back and back <= now)
        out.append({"name": name, "left": max(0, min(100, round(100 - used))) if known else None, "back": back,
                    "unread": read_at, "burn": _num(w.get("burn_pct_per_h")) or 0.0})
    return out


def pace(ws: list[dict], now: _dt.datetime) -> str:
    ends = [(now + _dt.timedelta(hours=w["left"] / w["burn"]), w) for w in ws if w["left"] is not None and w["burn"] > 0
            and w["back"] and w["left"] / w["burn"] < 24 * 14]
    short = sorted((e for e in ends if e[0] < e[1]["back"]), key=lambda e: e[0])
    if short:
        return f"runs out {day_part(short[0][0], now)}"
    return "lasts to the reset" if any(w["left"] is not None for w in ws) else ""


LINGER = 120                     # s: a chat between two turns still counts as working, so its row does not come and go
JOB_MAX = 6 * 3600               # s: a background command older than this is a server or a watcher, not a job


def chats(now: float) -> list[tuple[Path, str, str]]:
    """(folder, "turn" or "job", chat name) of each Claude chat at work, from the status file Claude Code keeps for it
    (`busy`: a turn is running; `shell`: only a background command is)."""
    from agentrykit import ccsock
    out = []
    for f in (f for d in ccsock.sessions_dirs() for f in d.glob("*.json")):
        try:
            c = json.loads(f.read_text())
            age = now - float(c.get("statusUpdatedAt") or 0) / 1000
            if not ccsock._alive(int(c["pid"])):
                continue
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            continue
        st = c.get("status")
        kind = "turn" if st == "busy" or (st == "idle" and age < LINGER) else "job" if st == "shell" and age < JOB_MAX else ""
        if kind and c.get("cwd"):
            out.append((Path(c["cwd"]), kind, str(c.get("name") or "")))
    return out


def at_work(root: Path, cs: list[tuple[Path, str, str]]) -> tuple[str, str]:
    """("turn", "job" or "", what to say) for the project in `root`."""
    mine = [c for c in cs if c[0] == root or root in c[0].parents]
    turn = [c for c in mine if c[1] == "turn"]
    if turn:
        return "turn", ("Assistant" if any("assistant" in c[2].lower() for c in turn) else "A chat") + " on a task"
    return ("job", "Background job") if mine else ("", "")


def planned(ts: list[dict], now: _dt.datetime) -> str:
    """The next step the board has parked for a time in the coming day: "20:04 Deploy the bot"."""
    soon = []
    for t in ts:
        try:
            at = _dt.datetime.fromisoformat((t.get("wake") or {})["time"]).astimezone(now.tzinfo)
        except (KeyError, ValueError, TypeError):
            continue
        if t.get("status") == "parked" and now <= at <= now + _dt.timedelta(days=1):
            soon.append((at, plain(t["title"])))
    if not soon:
        return ""
    at, what = min(soon)
    return f"{'' if at.date() == now.date() else 'Tomorrow '}{at:%H:%M} {what}"


def _asked(n: dict, now: _dt.datetime) -> dict:
    """A need a project's chat put on the list (agentrykit.asks): its words, for whom when not the owner, until when."""
    from agentrykit import home as H
    what = re.sub(r"\s+", " ", term.clean(n["what"])).strip().rstrip(".")
    what = what[:1].upper() + what[1:]
    who = "" if n["who"].lower() in ("you", "owner", "the owner", H.owner_name().lower()) else f"{term.clean(n['who'])}: "
    due = _time(n["due"], now) if n.get("due") else None
    text = f"{who}{what}{f' (by {clock(due, now)})' if due else ''}"
    return {"project": n["project"], "key": n["key"], "text": text, "named": n["project"].lower() in text.lower()}


def gather_usage(now: _dt.datetime | None = None) -> dict:
    """Only the readings all panes share (allot.json, load.json): no project is read."""
    from agentrykit import home as H
    from agentrykit import load
    now = now or _dt.datetime.now().astimezone()
    ws = windows(H._read_json("allot.json"), now)
    return {"now": now, "part": "usage", "windows": ws, "pace": pace(ws, now), "load": load.read()}


def gather(now: _dt.datetime | None = None) -> dict:
    from agentrykit import home as H
    from agentrykit import asks, load, needs, web
    from agentrykit import registry as R
    now = now or _dt.datetime.now().astimezone()
    need, rows, quiet, done, cs = [], [], 0, 0, chats(now.timestamp())
    for p in R.load():
        if p.missing:
            rows.append({"project": p.name, "key": p.key, "state": BROKEN, "text": "Folder not found"})
            continue
        try:
            _, _, ts = web._read(p)
        except Exception:  # noqa: BLE001 - one unreadable project must not blank the pane
            rows.append({"project": p.name, "key": p.key, "state": BROKEN, "text": "Its board can't be read"})
            continue
        mine = needs.items(ts)
        for t in mine:
            text, named = todo(t, p.name)
            need.append({"project": p.name, "key": p.key, "text": text, "named": named})
        done += sum(t.get("status") == "done" and str(t.get("done_at") or "")[:10] == now.strftime("%Y-%m-%d") for t in ts)
        run = sorted((t for t in ts if t.get("status") == "in-progress"), key=lambda t: t.get("updated", ""), reverse=True)
        nxt = [t for t in ts if t.get("status") in ("new", "triaged")]
        if run:
            rows.append({"project": p.name, "key": p.key, "state": WORKING, "text": plain(run[0]["title"])})
            continue
        busy, doing = at_work(p.root, cs)
        plan = planned(ts, now)
        if busy == "turn" or (busy and not plan):       # a job beside a planned step is mostly the wait for it
            rows.append({"project": p.name, "key": p.key, "state": WORKING, "text": doing})
        elif plan:
            rows.append({"project": p.name, "key": p.key, "state": WAITING, "text": plan})
        elif nxt and not p.paused:
            rows.append({"project": p.name, "key": p.key, "state": WAITING, "text": "Next: " + plain(nxt[0]["title"])})
        elif not mine:
            quiet += 1
    rows.sort(key=lambda r: (BROKEN, WORKING, WAITING).index(r["state"]))
    need = [_asked(n, now) for n in asks.open_needs()] + need
    ws = windows(H._read_json("allot.json"), now)
    return {"now": now, "need": need, "rows": rows, "quiet": quiet, "done": done, "windows": ws, "pace": pace(ws, now),
            "load": load.read()}


# ---------------------------------------------------------------- drawing: a line is [(text, colour name)]
# ("", "@x") in a line draws nothing: from there on, a click opens x (a project's key, or STATUS)
def _w(segs) -> int:
    return sum(term.width(t) for t, _ in segs)


def _to(line: list, target: str) -> list:
    return [("", "@" + target)] + line


def _row(left: list, right: list, w: int) -> list:
    return left + [(" " * max(1, w - _w(left) - _w(right)), "")] + right if right else left


def _tone(left: int | None) -> str:
    return "dim" if left is None else "red" if left < VERY_LOW else "amber" if left < LOW else "green"


def _bar(left: int | None, n: int) -> list:
    k = 0 if left is None else min(n, max(1 if left else 0, round(n * left / 100)))
    return [("█" * k, _tone(left)), ("░" * (n - k), "track")]


def _left(w: dict) -> str:
    return "?" if w["left"] is None else f"{w['left']}%"


def _back(w: dict, now, short=False) -> str:
    if w["left"] is None:
        return f"not read since {clock(w['unread'], now)}" if w["unread"] else "not read yet"
    low = "low, " if w["left"] < LOW and not short else ""
    return f"{low}{'back' if short else 'back to full'} {clock(w['back'], now)}" if w["back"] else ""


def _quiet(d: dict) -> str:
    n = d["quiet"]
    return ("" if not n else f"{n} project{'s' if n > 1 else ''} quiet") if d["rows"] else "All quiet"


def _pace(d: dict, w: int) -> list:
    """Never cut: one line, or two when it is narrow."""
    if not d["pace"]:
        return []
    one = f"At this pace: {d['pace']}"
    return [[(x, "amber" if d["pace"].startswith("runs") else "dim")]
            for x in ([one] if len(one) <= w else ["At this pace", d["pace"]]) if len(x) <= w]


def _tiny(d: dict, w: int, h: int) -> list:
    n = len(d["need"])
    head = [(fit(f"{n} need{'s' if n == 1 else ''} you" if n else "All clear", w), BOLD if n else "dim")]
    out = [_to(head, d["need"][0]["key"]) if n else head]
    for x in d["windows"]:
        out += [[], _to(_row([(fit(x["name"], w - 5), "")], [(_left(x), _tone(x["left"]))], w), STATUS),
                _to([(fit(_back(x, d["now"], True), w), "dim")], STATUS)]
    return out[:h]


def _need(d: dict, w: int, lv: int) -> list:
    out = [_row([("NEEDS YOU", BOLD)], [(str(len(d["need"])), BOLD)] if d["need"] else [], w)]
    if not d["need"]:
        return out + [[(fit("Nothing needs you", w), "dim")]]
    cap = 3 if lv < 4 else 1
    for x in d["need"][:cap]:
        pn, room = x["project"], w - 2 - (0 if x["named"] else term.width(x["project"]) + 2)
        if term.width(x["text"]) <= room:
            out.append(_to(_row([("● ", "accent"), (x["text"], "")], [] if x["named"] else [(pn, "dim")], w), x["key"]))
            continue
        for i, t in enumerate(wrap(x["text"], w - 2, 3 if lv < 3 else 1)):
            out.append(_to([("  " if i else "● ", "accent"), (t, "")], x["key"]))
        if not x["named"]:
            out.append(_to([("  " + fit(pn, w - 2), "dim")], x["key"]))
    if len(d["need"]) > cap:
        out.append([(f"  and {len(d['need']) - cap} more", "dim")])
    return out


def _work(d: dict, w: int, lv: int) -> list:
    rows = d["rows"]
    out = [[("WORKING NOW" if any(r["state"] == WORKING for r in rows) else "PROJECTS", BOLD)]]
    cap = len(rows) if lv < 3 else 3 if lv < 5 else 1
    nw = min(max([term.width(r["project"]) for r in rows] or [0]), max(8, w // 3))
    # beside its name only when every task fits there whole, with its word; else each task has a line of its own
    beside = all(term.width(r["project"]) <= nw and nw + 4 + term.width(r["text"]) + 2 + len(r["state"]) <= w for r in rows)
    for r in rows[:cap]:
        sign, tone = SIGN[r["state"]]
        text = "" if r["state"] == WORKING else "dim"
        if beside:
            line = [(sign + " ", tone), (term.pad(r["project"], nw) + "  ", ""), (r["text"], text)]
            out.append(_to(_row(line, [(r["state"], tone)], w), r["key"]))
        elif lv < 4 or w < NARROW:
            word = [(r["state"], tone)] if term.width(r["project"]) + 4 + len(r["state"]) <= w else []
            out.append(_to(_row([(sign + " ", tone), (fit(r["project"], w - 2), "")], word, w), r["key"]))
            if lv < 4:
                for t in wrap(r["text"], w - 2, 2 if lv < 1 else 1):
                    out.append(_to([("  " + t, "dim")], r["key"]))
        else:
            out.append(_to([(sign + " ", tone), (term.pad(fit(r["project"], nw), nw) + "  ", ""),
                            (fit(r["text"], w - nw - 4), text)], r["key"]))
    rest = len(rows) - cap
    q = f"and {rest} more" if rest > 0 else _quiet(d)
    return out + ([[(fit(q, w), "dim")]] if q else [])


def _claude(d: dict, w: int, lv: int) -> list:
    now, narrow = d["now"], w < NARROW
    out = [[("CLAUDE LEFT", BOLD)]]
    for i, x in enumerate(d["windows"]):
        pct, lab = (_left(x), _tone(x["left"])), 0 if narrow else 9
        if i and lv < 0:
            out.append([])
        if narrow:
            out.append(_row([(x["name"], "")], [pct], w))
            if lv < 4:
                out.append(_bar(x["left"], w))
        else:
            out.append([(term.pad(x["name"], lab), "")] + _bar(x["left"], w - lab - 6) + [(pct[0].rjust(6), pct[1])])
        if lv < 6 and _back(x, now):
            out.append([(" " * lab + fit(_back(x, now, narrow), w - lab), "dim")])
    if not d["windows"]:
        out.append([("Not read yet", "dim")])
    pace_ = _pace(d, w) if lv < 3 else []
    return [_to(ln, STATUS) if ln else ln for ln in out + ([[]] if pace_ and lv < 0 else []) + pace_]


PARTS = (("tests", "▚", "amber", "Tests and builds"), ("chats", "█", "accent", "Chats"), ("kit", "▒", "accent", "AgentryKit itself"), ("other", "▓", "dim", "other"), ("free", "░", "track", "free"))


def _computer(d: dict, w: int, lv: int) -> list:
    """CPU and memory: tests and builds, chats, AgentryKit itself, other programs, free (agentrykit.load). The parts always make up the whole."""
    from agentrykit import load
    if lv > 5:
        return []
    x, out = d.get("load"), [[("THIS COMPUTER", BOLD)]]
    if not x:
        return [_to(ln, STATUS) for ln in out + [[("Not read yet", "dim")]]]
    cpu = load.whole(x["cpu"]) if x["cpu"] else None
    mem = load.whole(x["mem"], round(x["mem"]["total"] / (1 << 30) * 10))
    if lv > 3:
        out += [_row([(n, "")], [(v, "")], w) for n, v in (("CPU free", f"{cpu['free']}%" if cpu else "-"),
                                                           ("Memory free" if w > 20 else "Memory", f"{mem['free'] / 10:.1f} GB"))]
        return [_to(ln, STATUS) for ln in out]
    lab = 9 if w >= NARROW else 7
    for name, parts in (("CPU", x["cpu"]), ("Memory", x["mem"])):
        n = load.whole(parts, w - lab) if parts else None
        out.append([(term.pad(name, lab), "")] + ([(ch * n[k], tone) for k, ch, tone, _ in PARTS] if n else [(fit("Not read yet", w - lab), "dim")]))
    if lv < 0:
        out.append([])
    run = load.testers(x)
    for k, ch, tone, name in PARTS:
        if k == "tests" and run and w >= 27:        # whose tests: they are not the kit's own work
            room = w - 17                           # beside the mark, the % and the GB
            both = "Tests of " + ", ".join(run)
            name = both if len(both) <= room else fit(f"Tests of {run[0]}" + (f" +{len(run) - 1}" if run[1:] else ""), room)
        else:
            name = name if w >= 35 else {"tests": "tests", "kit": "kit"}.get(k, name.lower())
        out.append(_row([(ch + " ", tone), (name, "")], [((f"{cpu[k]}%" if cpu else "-").rjust(4), ""),
                                                         ((f"{mem[k] / 10:.1f} GB".rjust(10) if w >= 27 else f"{mem[k] / 10:.1f}G".rjust(6)), "")], w))
    return [_to(ln, STATUS) if ln else ln for ln in out]


def _blocks(d: dict, w: int, lv: int) -> list[list]:
    """The groups at level lv: -1 with extra air, 0 all of it, then less and less, from the bottom up."""
    if d.get("part"):
        return [_claude(d, w, lv), _computer(d, w, lv)]
    done = f"{d['done']} finished" if d["done"] else "Nothing finished yet"
    today = [[("TODAY", BOLD), ("   " + fit(done, w - 8), "")]] if lv < 2 else []
    return [_need(d, w, lv), _work(d, w, lv), _claude(d, w, lv), _computer(d, w, lv), today]


def _stack(blocks: list, gap: int) -> list:
    out = []
    for b in blocks:
        if b:
            out += ([[]] * gap if out else []) + b
    return out


def _beside(l: list, r: list, lw: int) -> list:
    n = max(len(l), len(r))
    l, r = l + [[]] * (n - len(l)), r + [[]] * (n - len(r))
    return [a + ([(" " * (lw - _w(a) + 4), "@" if a else "")] + b if b else []) for a, b in zip(l, r)]


def render(d: dict, w: int, h: int) -> list:
    """At most h lines of at most w columns, none of them cut by the terminal."""
    w = max(8, w)
    if (w < TINY or h < 6) and not d.get("part"):
        return _tiny(d, w, h)
    left, right = int(w > TINY), int(w >= NARROW + 2)       # a little air to the pane's borders
    w -= left + right
    out = []
    for lv in range(-1, 8):
        gap = 2 if lv < 0 else 1 if lv < 7 else 0
        if w >= WIDE and not d.get("part"):
            lw = (w - 4) * 55 // 100
            out = _beside(_stack(_blocks(d, lw, lv)[:2], gap), _stack(_blocks(d, w - 4 - lw, lv)[2:], gap), lw)
        else:
            out = _stack(_blocks(d, w, lv), gap)
        if len(out) <= h - (2 if lv < 0 else 0):
            break
    return [[(" " * left, "")] + ln if ln else ln for ln in out[:h]]


def targets(lines: list) -> list[tuple[int, int, str]]:
    """What can be opened: (row, first column, target), top to bottom, from 0."""
    out = []
    for y, ln in enumerate(lines):
        x = 0
        for text, c in ln:
            if c.startswith("@"):
                out.append((y, x, c[1:]))
            x += term.width(text)
    return out


def at(lines: list, x: int, y: int) -> str:
    """The target under column x of row y, "" for none."""
    hit = [t for row, col, t in targets(lines) if row == y and col <= x]
    return hit[-1] if hit else ""


def ansi(lines: list, theme: str = "", colour: bool = True, pick: str = "") -> list[str]:
    """The lines as text; the picked target's first line has "›" before it (and stands out in colour)."""
    pal, out = PALETTE[theme], []
    for ln in lines:
        s = ""
        for t, c in ln:
            if pick and c == "@" + pick and s.endswith(" "):
                s, pick = s[:-1] + term.paint("›", pal["pick"], colour), ""
            s += term.paint(t, pal.get(c, ""), colour)
        out.append(s.rstrip(" "))
    return out


# ---------------------------------------------------------------- live
ASK_BACKGROUND = "\x1b]11;?\x1b\\"
_PARTS = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[<\d+;\d+;\d+[Mm]|\x1b(?:\[[0-?]*[ -/]*[@-~]|O.)|.", re.S)
_RGB = re.compile(r"\x1b\]11;rgba?:([0-9a-fA-F]+)/([0-9a-fA-F]+)/([0-9a-fA-F]+)")


def theme_of(reply: str) -> str:
    """"dark" or "light" from the terminal's answer to ASK_BACKGROUND; "" when it is not one."""
    m = _RGB.match(reply)
    if not m:
        return ""
    r, g, b = (int(x, 16) / (16 ** len(x) - 1) for x in m.groups())
    return "light" if 0.2126 * r ** 2.2 + 0.7152 * g ** 2.2 + 0.0722 * b ** 2.2 > 0.18 else "dark"


def open_target(target: str) -> None:
    """Show that project's tab (or the status tab) and put the keyboard back in Home's chat. Types nothing."""
    from agentrykit import apex
    from agentrykit import cockpitbar as CB
    wid = next((w["id"] for w in apex._windows() if (w["name"] == CB.STATUS_TAB if target == STATUS else w["key"] == target)), "")
    focus_chat()
    if wid:
        apex.tmux("select-window", "-t", f"={apex.SESSION}:{wid}")


def open_status() -> None:
    """From the pane under a project's board: that project's Status tab, or Home's when the board is looked at in Home."""
    import os
    from agentrykit import apex
    from agentrykit import cockpitbar as CB
    seen = [ln.split(None, 1) for ln in apex.tmux("list-clients", "-F", "#{client_activity} #{client_session}").splitlines()]
    focus_chat()
    pane = apex.tmux("list-panes", "-a", "-F", "#{pane_id} #{session_name}").splitlines()
    mine = {ln.split(None, 1)[1] for ln in pane if ln.split(None, 1)[0] == os.environ.get("TMUX_PANE")}
    here = max((s for s in seen if len(s) == 2 and s[1] in mine), default=None)
    if here:
        apex.tmux("select-window", "-t", f"={here[1]}:{CB.STATUS_TAB}")


class Mode:
    """The project's mode as the pane's title, and Shift+Tab to change it: what the task box used to do."""

    def __init__(self):
        from agentrykit import board as B
        self.root, self.shown = B.project_root(), None

    def show(self) -> None:
        import os
        from agentrykit import apex, taskbox
        try:
            on, _ = taskbox.mode(self.root)
        except Exception:  # noqa: BLE001 - an unreadable switch file now; the next look tries again
            return
        if on != self.shown and os.environ.get("TMUX_PANE"):
            apex.tmux("select-pane", "-t", os.environ["TMUX_PANE"], "-T", taskbox.MODE_ON if on else taskbox.MODE_OFF)
            self.shown = on

    def change(self) -> None:
        from agentrykit import apex, taskbox
        try:
            why = taskbox.toggle(self.root)
        except Exception as e:  # noqa: BLE001 - the pane keeps running
            why = str(e).splitlines()[0] if str(e) else type(e).__name__
        if why:
            apex.tmux("display-message", why.replace("#", "##"))
        self.show()


def focus_chat() -> None:
    import os
    from agentrykit import apex
    pane = os.environ.get("TMUX_PANE")
    if pane:                    # a click made this pane the active one: what is typed next belongs in the chat
        first = apex.tmux("list-panes", "-t", pane, "-F", "#{pane_id}").split()
        if first and first[0] != pane:
            apex.tmux("select-pane", "-t", first[0])


# the pane's width as the owner set it, kept for the next time Home opens
def _size_file():
    from agentrykit import home as H
    return H.home_dir() / "panel.json"


def saved_size() -> dict:
    try:
        d = json.loads(_size_file().read_text())
        return {k: int(d[k]) for k in ("width", "window", "height")}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def keep_size(last_window: int) -> int:
    """Save the pane's width when its border was moved (not when the terminal itself changed, nor while a pane is zoomed);
    returns the window's width."""
    import os
    from agentrykit import apex
    f = apex.tmux("display-message", "-p", "-t", os.environ.get("TMUX_PANE", ""),
                  "#{pane_width} #{window_width} #{window_height} #{window_zoomed_flag}").split()
    if len(f) != 4 or not all(x.isdigit() for x in f) or f[3] == "1":
        return last_window
    width, window, height = map(int, f[:3])
    if width < window and (window == last_window or not saved_size()):
        try:
            _size_file().write_text(json.dumps({"width": width, "window": window, "height": height}))
        except OSError:
            pass
    return window


def _safe_gather(part: str = "") -> dict:
    from agentrykit import registry as R
    if part:
        return gather_usage()
    try:
        return gather()
    except R.RegistryError:
        now = _dt.datetime.now().astimezone()
        return {"now": now, "need": [], "rows": [{"project": "Projects", "key": "", "state": BROKEN,
                "text": "The list of projects can't be read"}], "quiet": 0, "done": 0, "windows": [], "pace": "",
                "load": None}


def run(every: float = 0, out=None, part: str = "") -> int:
    """`ak home panel [usage] [--watch N]`: once, or live until the pane closes."""
    out = out or sys.stdout
    colour = term.colour_on(out)
    if not every or not (out.isatty() and sys.stdin.isatty()):
        w = shutil.get_terminal_size((80, 24)).columns if out.isatty() else 80
        out.write("\n".join(ansi(render(_safe_gather(part), w, 200), "", colour)) + "\n")
        return 0
    from agentrykit.boardpane import _Keys, draw

    class Keys(_Keys):
        settle = 0              # follow the border while it is dragged
        split = staticmethod(_PARTS.findall)

    keep = (lambda last: last) if part else keep_size       # only Home's own pane remembers its width
    go = (lambda target: open_status()) if part else open_target
    mode = Mode() if part else None
    d, theme, pick, shown = _safe_gather(part), "", "", ""
    read_at = time.monotonic()
    try:
        with Keys(out, renew=lambda: not pick) as keys:
            window = keep(0)
            out.write(ASK_BACKGROUND)
            out.flush()
            first = keys.read(0.3)          # nearly always the answer, so the first picture has its colours
            theme = theme_of(first)
            while True:
                if mode:
                    mode.show()
                w, h = shutil.get_terminal_size((40, 24))
                lines = render(d, w, h)
                can = list(dict.fromkeys(t for _, _, t in targets(lines) if t))
                pick = pick if pick in can else ""
                text = draw(ansi(lines, theme, colour, pick))
                if text != shown or keys.resized:       # nothing changed: nothing is written, nothing flickers
                    out.write(text)
                    out.flush()
                    shown = text
                if keys.resized:
                    keys.resized = False
                    window = keep(window)
                k = keys.read(max(0.05, every - (time.monotonic() - read_at)))
                m = re.match(r"\x1b\[<0;(\d+);(\d+)([Mm])", k)
                if m and m[3] == "m":
                    target = at(lines, int(m[1]) - 1, int(m[2]) - 1)
                    go(target) if target else focus_chat()
                elif k in ("\x1b[A", "\x1b[B", "\x1bOA", "\x1bOB", "j", "k") and can:
                    step = 1 if k in ("\x1b[B", "\x1bOB", "j") else -1
                    pick = can[(can.index(pick) + step) % len(can)] if pick else can[0 if step > 0 else -1]
                elif k in ("\r", "\n") and pick:
                    go(pick)
                    pick = ""
                elif k == "\x1b":
                    pick = ""
                elif mode and k == "\x1b[Z":
                    mode.change()
                elif k.startswith("\x1b]11;"):
                    theme = theme_of(k) or theme
                if time.monotonic() - read_at >= every:
                    d, read_at = _safe_gather(part), time.monotonic()
                    out.write(ASK_BACKGROUND)           # the terminal's theme may have changed
                    out.flush()
    except KeyboardInterrupt:
        pass
    return 0
