"""The machine ticker: one loop per machine over every registered project.

    ak home tick [--once] [--dry-run]   # the loop (foreground); --once = one pass, printing what it did
    ak home tick start|stop|status      # background loop by its pid file (never by pattern)
    ak home unit                        # write a systemd user unit for the loop

`ak home` (agentrykit.home) adds these verbs through `register_home(hsub)` and calls
`ensure_running()` when Home opens and `stop()` on `ak home down`.

Every `home.tick_sec` (projects.toml [home], default 30) one pass:

1. Read the registry and each project's board (read-only) and write `_home/overview.json`: the one
   file the Home table and the web page read.
2. Compute the machine allotment (capacity.allot) and write `_home/allot.json`; each project's
   dispatch caps its max_chats by it.
3. On-demand start of a project's top chat (cockpit.start_top, no attach) when a message waits in
   `_home/outbox/<key>/`, when it has queued tickets and an allotment > 0, or when a ticket went
   blocked/review since the last pass. Its watcher is started too (idempotent), so dispatch runs there.
   A project whose top chat or a worker runs, and is not stopped, gets its watcher back if it died.
   Waiting messages are typed into the chat on the first pass that finds it running (a chat started
   this pass gets them on the next one, once it has booted).
4. Idle close after `lead.idle_close_min` (when the project sets it, else `[home] idle_close_min`; 20; 0 = never): no new transcript bytes, no board note by
   the top chat, no waiting message, no worker of that project running and no queued work it has slots
   for, no background command or watch of the chat still running. Close = type `/exit`; a later pass (>= 10 s on) kills that window only, by its window id (the
   board pane beside the chat outlives /exit). The next start reads the board, so nothing is lost.
5. Home's main chat that exited (its pane closed or dead) while Home runs is started again, same chat, at most
   3 times an hour (logins.keep_home).
6. Usage (agentrykit/usagewatch.py): the login's /usage is read in the background every usage.read_every_min
   (the watchers do the same; one machine-wide gate staggers them).
7. Whatever else logins.home_chat does (nothing, unless an add-on answers).
8. Digest (agentrykit/digest.py): once a day, on the first pass after `[home] digest_hour` (7; -1 = never),
   `_home/digest.md` is rebuilt from each project's board notes, merge and main-check events and alerts since the
   last digest.
9. Stall alarm: when a message has waited for Home's main chat `[home] stall_alarm_min` (15; 0 = never),
   the owner is asked on Slack, in two plain sentences, to clear what is on its screen (ownernote.py); once
   more after `[home] stall_realert_min` (120; 0 = once).
10. Never block (agentrykit/stallguard.py): a question open in a project's top chat is told to Home at
    once; the chat's own question (never a permission) is cancelled after 10 min without a key from the owner
    (announced, Esc, the chat told to take its default); after the laptop slept every queue is delivered and the
    watchers restart.
11. Login (agentrykit/loginguard.py): a Claude login that ran out is said once (Slack and Home), and to Home when
    it is back; until then the "work is stuck" and "silent" lines of the projects that wait for it are not sent.

`should_start` and `is_idle` are pure functions of a snapshot dict (see `snapshot`), tested with fake
clocks. State between passes: `_home/tick-state.json`; log: `_home/tick.log`.
"""
from __future__ import annotations

import datetime as _dt
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

from agentrykit import capacity as CAP
from agentrykit import registry as R
from agentrykit.sleepclock import awake
from agentrykit import util
from agentrykit._ccommon import cfg_get

TICK_SEC = 30
IDLE_CLOSE_MIN = 20
EXIT_GRACE_SEC = 10
ATTENTION = ("blocked", "review")


def home_dir() -> Path:
    return CAP.home_state_dir()


def _now() -> _dt.datetime:
    return _dt.datetime.now().astimezone()


def _iso(t: _dt.datetime) -> str:
    return t.isoformat(timespec="seconds")


def _parse(s) -> _dt.datetime | None:
    try:
        t = _dt.datetime.fromisoformat(str(s))
    except (TypeError, ValueError):
        return None
    return t if t.tzinfo else t.astimezone()


# ---------------------------------------------------------------- snapshot (the only I/O-heavy read)

def _transcript_bytes(root: Path, cfg: dict) -> int:
    from agentrykit import tokens as T
    n, todo = 0, [str(d) for d in T.transcript_dirs(root, cfg)]
    while todo:
        try:
            with os.scandir(todo.pop()) as it:
                for e in it:
                    if e.is_dir(follow_symlinks=False):
                        todo.append(e.path)
                    elif e.name.endswith(".jsonl"):
                        n += e.stat().st_size
        except OSError:
            pass
    return n


_READ: dict[str, object] = {}


def _tickets(board) -> list[dict]:
    """Every ticket, read again only when one was written (boardpane.when_changed). Only to look at."""
    from agentrykit.boardpane import when_changed
    key = str(board.dir)
    if key not in _READ:
        _READ[key] = when_changed(board.all, [board.dir], at_most=120)
    return _READ[key]()


def _workers(root: Path, cfg: dict) -> int:
    from agentrykit import board as B
    from agentrykit import headless as H
    from agentrykit import launch as L
    n = len(L.parse_panes(L.panes(cfg) or []))
    try:
        n += len(H.running(B.kit_state_dir(root, cfg)))
    except Exception:  # noqa: BLE001 - no headless state: no headless workers
        pass
    return n


def _mode47(root: Path) -> bool:
    """47 mode (launch.mode47): the top chat is never closed for being idle, unless [home] idle_close_47 is 1
    (every inactive project is closed)."""
    from agentrykit import guard
    return guard.mode47_on(root)


def _close_min(root: Path) -> float:
    """The idle close in force for this project's top chat: 0 (never) in 47 mode unless idle_close_47 is 1."""
    return 0 if _mode47(root) and not R.home_value("idle_close_47") else _idle_close_min(root)


def _idle_close_min(root: Path) -> float:
    """The project's own `lead.idle_close_min` when its config file sets one, else the machine's
    `[home] idle_close_min` (the settings screen's Home section)."""
    from agentrykit import config as C
    try:
        own = cfg_get(C.load(root).raw, "lead.idle_close_min")
    except C.ConfigError:
        own = None
    return float(own if own is not None else R.home_value("idle_close_min"))


def snapshot(p: R.Project) -> dict:
    """Everything one pass needs to know about a project, as plain data."""
    snap = {"key": p.key, "name": p.name, "root": str(p.root), "priority": p.priority, "paused": p.paused,
            "stopped": p.stopped, "pause_window": p.pause_window, "missing": p.missing}
    if p.missing:
        return snap
    from agentrykit import board as B
    from agentrykit import cockpit as C
    from agentrykit import projects as PJ
    from agentrykit import roles as RO
    from agentrykit import watcher as W
    cfg = B.kit_config(p.root)
    top = RO.top_role(cfg)
    top_name = RO.top_chat_name(cfg, p.root.name)
    board = B.board_for(p.root, cfg)
    try:
        tickets = _tickets(board)
    except OSError:
        tickets = []
    waits = board.queued(tickets=tickets)
    queued = len(waits)
    counts = {"open": 0, "queued": queued, "in-progress": 0, "blocked": 0, "review": 0}
    for t in tickets:
        s = t.get("status")
        if s in PJ.OPEN:
            counts["open"] += 1
        elif s in counts and s != "queued":
            counts[s] += 1
    board_at = max((n.get("at", "") for t in tickets for n in t.get("notes") or [] if n.get("by") == top_name),
                   default="")
    snap.update(counts)
    snap["urgent"] = any(t.get("priority") in ("P0", "P1") for t in waits)
    from agentrykit import up as UP
    pane = W.lead_pane(cfg) if C.lead_enabled(cfg) else None
    closed = None if pane else UP.closed_at(B.kit_state_dir(p.root, cfg))
    new = {t["id"] for t in tickets if closed is None or B.parse_time(t["updated"]) > closed}
    if closed is not None:      # closed with `ak down`: only what came after it counts, and holds a slot
        snap["queued"] = sum(t["id"] in new for t in waits)
        snap["urgent"] = any(t.get("priority") in ("P0", "P1") for t in waits if t["id"] in new)
    from agentrykit import budget
    cost = budget.today(p.root, cfg, B.kit_state_dir(p.root, cfg))
    waiting = PJ.outbox(p.key).get(top, [])
    close = _close_min(p.root)
    workers = _workers(p.root, cfg)
    snap.update({
        "cost_today": round(cost["usd"], 2) if cost else None, "daily_cap": budget.daily_cap(cfg),
        "top_role": top, "top_name": top_name, "chat": C.lead_enabled(cfg),
        "top_pane": pane,
        "workers": workers,
        "watcher": bool(W.running_pid(p.root)),
        "max_chats": int(cfg_get(cfg, "limits.max_chats", 16) or 16),
        "idle_close_min": close,
        "attention": sorted(t["id"] for t in tickets if t.get("status") in ATTENTION and t["id"] in new),
        "outbox": len(waiting), "outbox_fyi": sum(bool(m.get("fyi")) for m in waiting),
        # only the idle close asks whether a chat grew; every old chat's file is looked at for it
        # (a chat with workers or waiting messages counts as active without it, see active_at)
        "transcript_bytes": _transcript_bytes(p.root, cfg) if pane and close > 0 and not workers and not waiting else 0,
        "top_board_at": board_at,
        "last": max((t.get("updated", "") for t in tickets), default=""),
    })
    return snap


# ---------------------------------------------------------------- pure decisions

def should_start(snap: dict, allot: int, prev: dict | None) -> str:
    """Why the top chat should start now ("" = it should not). `prev` = this project's last-pass state."""
    if snap.get("missing") or not snap.get("chat") or snap.get("top_pane"):
        return ""
    if snap.get("stopped"):     # `ak stop`: a waiting message is typed in after `ak resume`
        return ""
    real = snap.get("outbox", 0) - snap.get("outbox_fyi", 0)      # a note (--fyi) waits for the next start
    if real > 0:
        return f"{real} message(s) waiting"
    if snap.get("paused"):      # a pause stops the work, not the messages and the chat's own timers
        return ""
    if snap.get("queued") and allot > 0:
        return f"{snap['queued']} queued, {allot} slot(s)"
    seen = set((prev or {}).get("attention", snap.get("attention", [])))   # first sight is a baseline
    new = [t for t in snap.get("attention", []) if t not in seen]
    if new:
        return f"{', '.join(new)} needs a look (blocked/review)"
    return ""


def watcher_down(snap: dict) -> bool:
    """The project is up (its top chat or a worker runs, it is not stopped) but its watcher died.
    This ticker runs under systemd (`ak home unit`), so it is the one that brings the watcher back."""
    if snap.get("missing") or snap.get("stopped") or snap.get("watcher", True):
        return False
    return bool(snap.get("top_pane") or snap.get("workers"))


def active_at(snap: dict, prev: dict | None, now: _dt.datetime) -> _dt.datetime:
    """When the top chat last showed life: now, if anything moved since the last pass."""
    prev = prev or {}
    last = _parse(prev.get("active_at"))
    moved = (last is None or not prev.get("running") or snap.get("outbox") or snap.get("workers")
             or (snap.get("queued") and snap.get("allot", 0) > 0 and not snap.get("paused"))   # dispatch is due
             or snap.get("transcript_bytes") != prev.get("transcript_bytes")
             or snap.get("top_board_at") != prev.get("top_board_at"))
    return now if moved else last


def is_idle(snap: dict, prev: dict | None, now: _dt.datetime) -> bool:
    """The running top chat has done nothing for idle_close_min minutes (0 = never close)."""
    mins = snap.get("idle_close_min", IDLE_CLOSE_MIN)
    if not snap.get("top_pane") or not mins or mins <= 0:
        return False
    return now - active_at(snap, prev, now) >= _dt.timedelta(minutes=mins)


# ---------------------------------------------------------------- effects

TIMER_SOON_MIN = 15        # a chat whose own timer is due this soon is not closed for being idle


def _timers(s: dict, prev: dict | None, now: _dt.datetime, running: bool, lost: list[str] | None = None) -> list[dict]:
    """The top chat's own timers still to come (chattimers.pending). A closed chat sets none, so they are read once,
    when it is first seen closed, and kept in the ticker's state. One that came due after the chat's last sign of
    life is still to come; not on the very first look at a project, where it may be weeks old."""
    kept = (prev or {}).get("timers")
    if not running and kept is not None:
        return kept
    from agentrykit import board as B
    from agentrykit import chattimers as CT
    from agentrykit import share
    root = Path(s["root"])
    cfg = B.kit_config(root)
    f = share.transcript_of(B.kit_state_dir(root, cfg), cfg, s["top_role"], root)
    if f is None:
        return []
    alive = _dt.datetime.fromtimestamp(f.stat().st_mtime, _dt.timezone.utc)
    return CT.pending(f, alive if not running and (prev or {}).get("running") else now, lost)


EXIT_DIALOG = "Background work is running"      # what Claude Code asks after /exit when timers or jobs would end with it
_CRON = re.compile(r"(?<![\w*/,-])(?:[\d*][\d*/,-]*[ \t]+){4}[\d*][\d*/,-]*(?![\w*/,-])")


def _unknown_timers(screen: str, timers: list[dict]) -> list[str]:
    """Timers the exit dialog names that `timers` does not have: a form the transcript reader doesn't know."""
    text = re.sub(r"\x1b\[[0-9;]*m", "", screen or "")
    if EXIT_DIALOG not in text:
        return []
    known = {" ".join(str(t.get("cron", "")).split()) for t in timers}
    found = [" ".join(m.group().split()) for m in _CRON.finditer(text[text.rindex(EXIT_DIALOG):])]
    return [f"timer {c}" for c in dict.fromkeys(found) if c not in known]


def _keep_open(s: dict, prev: dict | None, cur: dict, lost: list[str], what: str) -> str:
    """The chat stays open because closing it would lose a timer: told to the main chat once per reason."""
    cur["kept_open"] = lost
    if (prev or {}).get("kept_open") == lost:
        return ""
    from agentrykit import home as H
    line = f"{s['name']}: {s['top_name']} is idle but stays open, closing it would lose {', '.join(lost)}"
    try:
        H.say(f"{line}. {what}", "ak home tick")
    except Exception as e:  # noqa: BLE001 - said in the log, the pass goes on
        line += f" (telling the main chat failed: {e})"
    return line


def _due(timers: list[dict], by: _dt.datetime) -> list[dict]:
    return [t for t in timers if (_parse(t.get("due")) or by) <= by]


def _remind(s: dict, t: dict) -> None:
    """A closed chat's own timer is due: it becomes a message, which starts the chat."""
    from agentrykit import projects as PJ
    due = _parse(t["due"]).astimezone().strftime("%d %b %H:%M")
    PJ.queue(s["key"], s["top_role"], "your own timer",
             f"{t['id']}, due {due}, while this chat was closed: {t['prompt'] or '(no text kept)'}")


def _is_done(root: Path, tid: str) -> bool:
    from agentrykit import board as B
    try:
        return B.board_for(root).get(tid).get("status") == "done"
    except Exception:  # noqa: BLE001 - no board or no such ticket: deliver it as before
        return False


def _urgent_first(msgs: list[dict], pane: str, only: bool) -> list[dict]:
    """The urgent messages before all others, but behind one of ours that still sits on the input line:
    nothing can be typed until its Enter is taken. What the same sender wrote before its urgent message goes in ahead
    of it: it often refers to that. `only`: leave the others out."""
    from agentrykit import watcher as W
    if not any(m.get("urgent") for m in msgs):
        return [] if only else msgs
    ident = W.pane_ident(pane) if any(m.get("pending") for m in msgs) else ""
    last = {m.get("by"): i for i, m in enumerate(msgs) if m.get("urgent")}      # sender -> its last urgent one
    first = [m for i, m in enumerate(msgs) if i <= last.get(m.get("by"), -1)]

    def rank(m: dict) -> int:
        if m.get("pending") and m.get("pending_in", ident) == ident:
            return 0
        return 1 if any(m is x for x in first) else 2
    return sorted((m for m in msgs if not only or rank(m) < 2), key=rank)


def _deliver_outbox(key: str, role: str, pane: str, root: Path | None = None, cfg: dict | None = None,
                    urgent: bool = False) -> int:
    """Type the waiting messages into `pane`, oldest first; clear the ones typed. Returns how many. Each
    typed message gets an audit line saying where it finally went (the `say` line only said "queued").
    An unsent draft on the input line is never typed over: the messages wait, and the stall alarm tells the owner.
    Urgent ones go first; `urgent`: only those (the sending command's own tries)."""
    from agentrykit import home as H
    from agentrykit import projects as PJ
    from agentrykit import watcher as W
    from agentrykit import web
    audit = ((lambda e: PJ._audit(root, e)) if root is not None
             else H.log_say if key == H.OUTBOX_KEY else None)          # Home's queue logs to _home/logs
    box = home_dir() / "outbox" / key
    f = box / role
    if not f.is_file():
        return 0
    with util.file_lock(box / ".lock"):
        msgs = [json.loads(x) for x in f.read_text().splitlines() if x.strip()]
        sent, done = 0, []
        for m in _urgent_first(msgs, pane, urgent):
            if not web.message_ok(key, role, m):         # claims the owner without the owner's signature
                done.append(m)
                if audit:
                    audit({"at": _now().isoformat(timespec="seconds"), "by": str(m.get("by", "")),
                           "verb": "say-dropped", "args": [role, m.get("text", "")], "ticket": "",
                           "before": {"delivered": "queued", "at": m.get("at", "")},
                           "after": {"delivered": "dropped", "why": "claims the owner, not signed"}})
                continue
            if m.get("ticket") and root is not None and _is_done(root, m["ticket"]):
                done.append(m)     # an answer about a ticket already done: its "Next: merge it" is stale
                continue
            text = f"[{m.get('by', 'main')}] {m.get('text', '')}"
            if m.get("pending") and m.get("pending_in") and m["pending_in"] != W.pane_ident(pane):
                m.pop("pending", None)     # typed into a chat since relaunched: its line is new, so type it again
                m.pop("pending_in", None)
            why = W.type_message(pane, text, cfg=cfg, pending=bool(m.get("pending")))
            if why:
                if W.may_hold_ours(why):   # ours may sit on the line: later only Enter, or, sent by hand, not again
                    m["pending"] = True
                    m["pending_in"] = W.pane_ident(pane)
                m["tries"] = m.get("tries", 0) + 1
                if audit and why != m.get("why"):     # each new outcome, timed (Home's queue is tried every 1 s)
                    audit({"at": _now().isoformat(timespec="seconds"), "by": m.get("by", "main"),
                           "verb": "say-not-sent", "args": [role, m.get("text", "")], "ticket": "",
                           "before": {"delivered": "queued", "at": m.get("at", "")},
                           "after": {"delivered": "queued", "where": pane, "why": why, "tries": m["tries"],
                                     **({"pending": True} if m.get("pending") else {})}})
                m["why"] = why
                break
            sent += 1
            done.append(m)
            if audit:
                audit({"at": _now().isoformat(timespec="seconds"),
                       "by": m.get("by", "main"), "verb": "say-delivered", "args": [role, m.get("text", "")],
                       "ticket": "", "before": {"delivered": "queued", "at": m.get("at", "")},
                       "after": {"delivered": "typed", "where": pane}})
        rest = [m for m in msgs if not any(m is d for d in done)]
        if rest:
            util.atomic_write(f, "".join(json.dumps(m, ensure_ascii=False) + "\n" for m in rest))
        else:
            f.unlink()
    return sent


STUCK_ALERT_SEC = 120      # a project message not typed for this long is said to Home's main chat, once


def _stuck_alert(key: str, name: str, top: str, now: _dt.datetime, prev: dict | None, cur: dict) -> str:
    """When the oldest message waiting for a
    project's chat has waited STUCK_ALERT_SEC, tell Home's main chat once (`ak home say`) where it sits, so a
    queue never fails silently. Remembered by that message's "at" in the ticker state; empty: nothing to say."""
    from agentrykit import home as H
    from agentrykit import projects as PJ
    waiting = [(role, m) for role, ms in PJ.outbox(key).items() for m in ms
               if cur.get("running") or not m.get("fyi")]      # a note to a closed project just waits
    if not waiting:
        return ""
    oldest = min(waiting, key=lambda rm: str(rm[1].get("at", "")))
    since = str(oldest[1].get("at", ""))
    cur["stuck_alerted"] = (prev or {}).get("stuck_alerted", "")
    t = _parse(since)
    waited = awake(t.timestamp(), now.timestamp()) if t is not None else 0.0   # not asleep time
    if t is None or waited < STUCK_ALERT_SEC or cur["stuck_alerted"] == since:
        return ""
    cur["stuck_alerted"] = since
    from agentrykit import watcher as W
    why = str(oldest[1].get("why") or "the chat is not running")
    if why == W.QUESTION_OPEN:      # stallguard names the question itself
        return ""
    mins = int(waited // 60)
    path = home_dir() / "outbox" / key / oldest[0]
    try:
        H.say(f"{len(waiting)} message(s) for {name} ({top or 'its chat'}) have waited {mins} min and were not "
              f"typed ({why}); they sit in {path}. The ticker "
              f"keeps trying every pass.", "ak")
    except Exception as e:  # noqa: BLE001 - say it in the tick log, keep ticking
        return f"{name}: {len(waiting)} message(s) stuck {mins} min; telling the main chat failed: {e}"
    return f"{name}: told the main chat {len(waiting)} message(s) stuck {mins} min"


def _deliver_home(dry_run: bool = False) -> list[str]:
    """Messages queued for Home's main chat (`ak home say`, a rename's note) go in, oldest first."""
    from agentrykit import home as H
    from agentrykit import projects as PJ
    from agentrykit import chatpane as CP
    n = len(PJ.outbox(H.OUTBOX_KEY).get(H.OUTBOX_ROLE, []))
    pane = CP.home_pane() if n else None
    if not pane or pane["dead"]:
        return []
    if not dry_run:
        n = _deliver_outbox(H.OUTBOX_KEY, H.OUTBOX_ROLE, pane["pane"], cfg=H.QUIET_CFG)
    return [f"Home: typed {n} waiting message(s) into the main chat"] if n else []


def _tell_senders(msgs: list[dict], mins: int) -> None:
    """The projects whose messages to Home are stuck hear it once, in their running top chats: "queued" was the
    last they knew, and they may have another way to reach Home. A stopped chat is not started for this."""
    from agentrykit import board as B
    from agentrykit import projects as PJ
    from agentrykit import roles as RO
    for by in sorted({str(m.get("by", "")) for m in msgs}):
        n = sum(m.get("by") == by for m in msgs)
        try:
            cfg = B.kit_config(PJ._project(by).root)
            top = RO.top_role(cfg)
            if PJ._live_targets(cfg, top, top):
                PJ.say(by, None, f"{n} message(s) from you to Home have waited {mins} min: its input line is not free. "
                                 f"They stay queued and are retried; do not send them again.")
        except Exception:  # noqa: BLE001 - not a project (a bridge, the kit itself) or not reachable: the alarm stands
            continue


def _home_owner_text(name: str, why: str, screen: str) -> str:
    """What only the owner can clear on Home's screen, in plain words; "" = nothing for the owner to do."""
    from agentrykit import watcher as W
    if W.pending_prompt(screen):
        return f"{name}'s chat is waiting for your answer to a question on its screen. Please answer it at the computer."
    if why.startswith("the owner used this pane") or why in ("the pane is gone", "the chat is mid-turn"):
        return ""
    if "copy-mode" in why:
        return f"{name}'s chat is scrolled back and takes no messages. Please press q in its window at the computer."
    if W.read_screen(screen)["draft"]:
        return (f"{name}'s chat takes no messages because a text on its input line was never sent. "
                "Please send it or clear it at the computer.")
    return f"{name}'s chat takes no messages at the moment. Please look at its window at the computer."


def _home_stall_alarm(now: _dt.datetime) -> str:
    """Home can sit for hours on its own question dialog or an unsent draft, every queued message refused, and
    nobody knows. So when the oldest message waiting for Home's main chat has waited `[home] stall_alarm_min` awake
    minutes, the owner is asked on Slack to clear what is there: Home itself cannot be told, it is the stuck chat.
    Two plain sentences, only when there is something for the owner to do, never what waits; once more after
    `[home] stall_realert_min` (120) awake minutes, then no more. The projects whose messages wait hear it too.
    Remembered in `_home/home-stall.json` ({at: that message's "at", alarmed, count})."""
    from agentrykit import home as H
    from agentrykit import projects as PJ
    from agentrykit import ownernote as ON
    from agentrykit import stallguard as SG
    limit = R.home_value("stall_alarm_min")
    msgs = PJ.outbox(H.OUTBOX_KEY).get(H.OUTBOX_ROLE, [])
    if not limit or not msgs:
        return ""
    oldest = min(msgs, key=lambda m: (_parse(m.get("at")) or now).timestamp())
    since = str(oldest.get("at", ""))
    t = _parse(since)
    waited = awake(t.timestamp(), now.timestamp()) if t is not None else 0.0
    f = home_dir() / "home-stall.json"
    try:
        prev = json.loads(f.read_text())
        told, last = prev.get("at"), _parse(prev.get("alarmed"))
    except (OSError, ValueError, AttributeError):
        prev, told, last = {}, None, None
    if t is None or waited < limit * 60:
        return ""
    again = told == since
    gap = SG.realert_sec()
    if again and (int(prev.get("count", 0)) >= HOME_ALARMS or not gap or last is None
                  or awake(last.timestamp(), now.timestamp()) < gap):
        return ""
    screen = ""
    try:
        from agentrykit import chatpane as CP
        from agentrykit import watcher as W
        pane = CP.home_pane()
        screen = W._capture(pane["pane"]) if pane and not pane["dead"] else ""
    except Exception:  # noqa: BLE001 - the alarm goes out without the screen
        pass
    n = int(prev.get("count", 0)) + 1 if again else 1
    util.atomic_write(f, json.dumps({"at": since, "alarmed": _iso(now), "count": n}) + "\n")
    mins = int(waited // 60)
    if not again:
        _tell_senders(msgs, mins)
    text = _home_owner_text(H.assistant_name() or "Home", str(oldest.get("why") or ""), screen)
    why = ON.send("home-stall", text, now.timestamp()) if text else "nothing the owner could do"
    return (f"main chat: {len(msgs)} message(s) stuck {mins} min; "
            + (why if why else f"asked the owner on Slack{f' (reminder {n})' if again else ''}"))


HOME_ALARMS = 2          # per stall: the first one and one reminder


HOME_FLUSH_SEC = 1.0     # between passes, a waiting Home message is tried this often


def _home_waiting() -> bool:
    """Anything queued for Home's main chat: one stat, so an empty queue costs nothing between passes."""
    from agentrykit import home as H
    try:
        return (home_dir() / "outbox" / H.OUTBOX_KEY / H.OUTBOX_ROLE).stat().st_size > 0
    except OSError:
        return False


def _idle(seconds: float, stop: dict, *, clock=time.monotonic, sleep=time.sleep) -> None:
    """Wait for the next pass. Meanwhile, every HOME_FLUSH_SEC, try the Home queue: `ak home say` queues
    while the owner types in Home, which in a live chat is most of the time, so its messages go in soon after
    20 s of quiet rather than at the next full pass. Delivery keeps type_message's rules (quiet, never a draft)."""
    end = clock() + seconds
    nxt = clock() + HOME_FLUSH_SEC
    while not stop["now"] and clock() < end:
        sleep(min(1.0, end - clock()))
        if clock() >= nxt:
            nxt = clock() + HOME_FLUSH_SEC
            if _home_waiting():
                try:
                    _deliver_home()
                except Exception as e:  # noqa: BLE001 - say it, keep waiting
                    print(f"ak home tick: Home delivery failed: {type(e).__name__}: {e}", file=sys.stderr)


def _start(root: Path) -> list[str]:
    from agentrykit import board as B
    from agentrykit import cockpit as C
    from agentrykit import watcher as W
    cfg = B.kit_config(root)
    did = C.start_top(root, cfg)
    did.append(W.start(root))
    return did


def _send_exit(pane: str) -> bool:
    from agentrykit import watcher as W
    return W.send_exit(pane)       # refuses over a draft, mid-turn, in copy-mode or with a dialog open


def _screen(pane: str) -> str:
    from agentrykit import watcher as W
    return (W._capture(pane) or "") if pane else ""


def _window_of(pane: str) -> str:
    r = subprocess.run(["tmux", "-u", "display-message", "-p", "-t", pane, "#{window_id}"], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else ""


def _background(pane: str) -> bool:
    """A background command or watch of the chat in `pane` still runs. It would end with the chat, and nobody would
    hear what it waited for."""
    from agentrykit import reap
    host = reap.Host()
    r = subprocess.run(["tmux", "-u", "display-message", "-p", "-t", pane, "#{pane_pid}"], capture_output=True, text=True)
    return reap.background(reap._chat_pids(r.stdout.strip(), host), host)


def _kill_window(window: str) -> None:
    """Kill the top chat's window by its id (the board pane beside the chat outlives /exit). Never by name."""
    if window.startswith("@"):
        r = subprocess.run(["tmux", "-u", "display-message", "-p", "-t", window, "#{session_name}"],
                           capture_output=True, text=True)
        sess = r.stdout.strip()
        if sess == "agentrykit-home":   # the window is linked into Home too: find the project's session
            r = subprocess.run(["tmux", "-u", "list-windows", "-a", "-F", "#{session_name} #{window_id}"],
                               capture_output=True, text=True)
            sess = next((ln.split(" ")[0] for ln in r.stdout.splitlines()
                         if ln.endswith(" " + window) and not ln.startswith("agentrykit-home ")), "")
        subprocess.run(["tmux", "-u", "kill-window", "-t", window], capture_output=True)
        rows = subprocess.run(["tmux", "-u", "list-panes", "-s", "-t", f"={sess}", "-F", "#{window_name}|#{@ak_idle}"],
                              capture_output=True, text=True).stdout.split() if sess else []
        from agentrykit import launch as L
        busy = [r for r in rows if not r.startswith(L.STATUS_WINDOW + "|") and not r.endswith("|1")]
        if rows and not busy:   # only the Status tab and idle role tabs are left: close the session
            subprocess.run(["tmux", "-u", "kill-session", "-t", f"={sess}"], capture_output=True)


def _usage(snaps: list[dict], now: _dt.datetime):
    """The machine's usage: the first project (high priority first) whose chain answers."""
    from agentrykit import board as B
    from agentrykit import dispatch as D
    order = {p: i for i, p in enumerate(R.PRIORITIES)}
    for s in sorted((s for s in snaps if not s.get("missing")), key=lambda s: (order.get(s["priority"], 1), s["key"])):
        root = Path(s["root"])
        try:
            cfg = B.kit_config(root)
            u = CAP.usage(root, cfg, now, D.load_limited(B.kit_state_dir(root, cfg)))
        except Exception:  # noqa: BLE001 - one project's broken config must not stop the machine
            continue
        if u is not None:
            return u
    return None


def _load_state() -> dict:
    try:
        return json.loads((home_dir() / "tick-state.json").read_text())
    except (OSError, ValueError):
        return {}


def _log(lines: list[str], now: _dt.datetime) -> None:
    if not lines:
        return
    f = home_dir() / "tick.log"
    f.parent.mkdir(parents=True, exist_ok=True)
    with f.open("a") as fh:
        for line in lines:
            fh.write(f"{_iso(now)} {line}\n")


def tick(now: _dt.datetime | None = None, *, dry_run: bool = False) -> list[str]:
    """One pass over every registered project. Returns what it did (or would do, with dry_run). A real pass
    holds _home/tick.lock, so `ak home tick --once` and the loop never run a pass at the same time."""
    if dry_run:
        return _tick(now, dry_run=True)
    home_dir().mkdir(parents=True, exist_ok=True)
    with util.file_lock(home_dir() / "tick.lock"):
        return _tick(now)


def _weekly_stop_note(usage, home: dict, now: _dt.datetime) -> list[str]:
    """With [home] weekly_cap 0, tell the main chat once per weekly reset when the week reaches weekly_stop_pct,
    so the owner hears it. Logged in tick.log through the returned line."""
    from agentrykit import home as H
    from agentrykit import logins
    w = CAP.weekly_stopped(usage, home)
    f = home_dir() / "weekly-stop.json"
    try:
        told = json.loads(f.read_text()).get("resets_at")
    except (OSError, ValueError, AttributeError):
        told = None
    if w is None and told and any(x.name in CAP.WEEKLY_NAMES and x.used_pct < CAP.weekly_stop(home) - 5
                                  for x in (usage.windows if usage else ())):
        f.unlink(missing_ok=True)            # the week was reset early, same reset time: say it again next time
    if w is None or told == (w.resets_at or "?"):
        return []
    H.say((f"Weekly usage is at {w.used_pct:.0f}% (weekly_cap is off, stop at {CAP.weekly_stop(home):g}%): no new "
          f"worker chats start until it resets{' at ' + w.resets_at[:16].replace('T', ' ') if w.resets_at else ''}. "
          + logins.get().when_full).rstrip(), "ak")
    util.atomic_write(f, json.dumps({"resets_at": w.resets_at or "?", "at": _iso(now)}) + "\n")
    return [f"weekly window at {w.used_pct:.0f}%: told the main chat (weekly_cap off)"]


def usage_now(now: _dt.datetime | None = None) -> CAP.Usage | None:
    return _usage([snapshot(p) for p in R.load()], now or _now())


def _lift_window_pauses(snaps: list[dict], usage: CAP.Usage | None, now: _dt.datetime) -> list[str]:
    """A pause set for a usage window ends with it; one a person set never ends here."""
    did = []
    for s in snaps:
        mark = s.get("pause_window")
        if mark and CAP.window_over(mark, usage, now) and R.lift_window_pause(s["key"], mark):
            s["paused"] = s["stopped"] = False
            did.append(f"{s['name']}: the usage window it was paused for is over; resumed")
    return did


def _tick(now: _dt.datetime | None = None, *, dry_run: bool = False) -> list[str]:
    now = now or _now()
    home = R.home()
    snaps = [snapshot(p) for p in R.load()]
    usage = _usage(snaps, now)
    lifted = [] if dry_run else _lift_window_pauses(snaps, usage, now)
    demands = [CAP.Demand(id=s["key"], priority=s["priority"], queued=s.get("queued", 0), running=s.get("workers", 0),
                          paused=s["paused"], own_max_chats=s.get("max_chats", 16), urgent=s.get("urgent", False)) for s in snaps if not s.get("missing")]
    cost = None if dry_run else CAP.chat_cost(usage, sum(x.running for x in demands), now)
    slots = CAP.allot(demands, usage, home, now, cost)
    for s in snaps:
        if not s.get("missing"):
            s["allot"] = slots.get(s["key"], 0)
    saved = _load_state()
    old = saved.get("projects", {})
    st: dict[str, dict] = {}
    did: list[str] = lifted
    for s in snaps:
        key, prev = s["key"], old.get(s["key"])
        if s.get("missing"):
            continue
        cur = {"attention": s["attention"], "transcript_bytes": s["transcript_bytes"],
               "top_board_at": s["top_board_at"], "running": bool(s["top_pane"])}
        pane = s["top_pane"]
        closing = (prev or {}).get("closing")
        if closing:                         # /exit went out on an earlier pass: finish the close
            over = now - (_parse(closing.get("at")) or now) >= _dt.timedelta(seconds=EXIT_GRACE_SEC)
            lost = _unknown_timers(_screen(closing.get("pane", "")), closing.get("timers", [])) if over and pane else []
            if lost and not dry_run:
                did.append(_keep_open(s, prev, cur, lost, "Its exit dialog is still on the screen: \"stay\" there keeps "
                                                          "the timer, \"exit\" ends it. The kit presses no key there."))
                subprocess.run(["tmux", "-u", "set-option", "-w", "-u", "-t", closing.get("window", ""), "@ak_closing"],
                               capture_output=True)
            elif over:
                did.append(f"{s['name']}: closed {s['top_name']} (idle)")
                if not dry_run:
                    _kill_window(closing.get("window", ""))
                cur["running"] = False
            else:
                cur["closing"] = closing
                cur["running"] = s["closing"] = True
            st[key] = cur
            continue
        if watcher_down(s) and (pane or not should_start(s, slots.get(key, 0), prev)):   # a start brings it anyway
            did.append(f"{s['name']}: restarted its watcher (it had stopped)")
            if not dry_run:
                try:
                    from agentrykit import watcher as W
                    W.start(Path(s["root"]))
                except Exception as e:  # noqa: BLE001 - say it, keep ticking the others
                    did.append(f"{s['name']}:   watcher start failed: {type(e).__name__}: {e}")
        if pane:
            if s["outbox"] and (prev or {}).get("running"):
                n = s["outbox"] if dry_run else _deliver_outbox(key, s["top_role"], pane, Path(s["root"]))
                if n:
                    did.append(f"{s['name']}: typed {n} waiting message(s) into {s['top_name']}")
            idle, lost = is_idle(s, prev, now) and not s["outbox"], []
            timers = _timers(s, prev, now, True, lost) if idle else []
            if (prev or {}).get("kept_open") and not lost and idle:
                lost = _unknown_timers(_screen(pane), timers)       # its exit dialog is still open
            if lost:
                line = "" if dry_run else _keep_open(s, prev, cur, lost, "Set the timer again there, or close the chat yourself.")
                if line:
                    did.append(line)
            elif idle and _background(pane):
                cur["background"] = True
                if not (prev or {}).get("background"):
                    did.append(f"{s['name']}: {s['top_name']} is idle but stays open: a background command of its own still runs")
            elif idle and not _due(timers, now + _dt.timedelta(minutes=TIMER_SOON_MIN)):
                window = "" if dry_run else _window_of(pane)
                if dry_run or (window and _send_exit(pane)):
                    did.append(f"{s['name']}: {s['top_name']} idle {s['idle_close_min']:g} min, sent /exit")
                    cur["closing"] = {"pane": pane, "window": window, "at": _iso(now), "timers": timers}
                    s["closing"] = True               # stallguard: the exit dialog is the kit's own
                    subprocess.run(["tmux", "-u", "set-option", "-w", "-t", window, "@ak_closing", "1"],
                                   capture_output=True)   # the watcher must not bring it back in place
            cur["active_at"] = _iso(active_at(s, prev, now))
        else:
            timers = _timers(s, prev, now, False)
            for t in _due(timers, now):       # the chat's own timers never fire while it is closed
                did.append(f"{s['name']}: {s['top_name']}'s own timer {t['id']} is due")
                if not dry_run:
                    _remind(s, t)
                s["outbox"] += 1
            cur["timers"] = [t for t in timers if t not in _due(timers, now)]
            why = should_start(s, slots.get(key, 0), prev)
            if why:
                did.append(f"{s['name']}: start {s['top_name']} ({why})")
                if not dry_run:
                    try:
                        did += [f"{s['name']}:   {x}" for x in _start(Path(s["root"]))]
                        cur["running"] = True
                    except Exception as e:  # noqa: BLE001 - say it, keep ticking the others
                        did.append(f"{s['name']}:   start failed: {type(e).__name__}: {e}")
            cur["active_at"] = _iso(now)
        line = "" if dry_run else _stuck_alert(key, s["name"], s.get("top_name", ""), now, prev, cur)
        if line:
            did.append(line)
        st[key] = cur
    try:
        did += _deliver_home(dry_run)
    except Exception as e:  # noqa: BLE001 - say it, keep ticking
        did.append(f"main chat: delivery failed: {type(e).__name__}: {e}")
    if not dry_run:
        try:        # Home's own queue stuck: the owner hears it in a Slack DM, once per oldest message
            line = _home_stall_alarm(now)
            if line:
                did.append(line)
        except Exception as e:  # noqa: BLE001 - say it, keep ticking
            did.append(f"main chat: stall alarm failed: {type(e).__name__}: {e}")
    from agentrykit import logins
    try:            # Home's main chat is kept running
        did += logins.get().keep_home(now.timestamp(), dry_run)
    except Exception as e:  # noqa: BLE001 - say it, keep ticking
        did.append(f"main chat: keeping it running failed: {type(e).__name__}: {e}")
    did += logins.get().home_chat(now.timestamp(), dry_run)
    if not dry_run:  # Home and the top chats never block on an unanswered question; recover after sleep
        from agentrykit import stallguard as SG
        did += SG.tick(snaps, now.timestamp())
        from agentrykit import chatpane as CP
        try:
            if CP.follow_home(CP.home_pane()):
                did.append("the main chat runs under a new session id; recorded it")
        except Exception as e:  # noqa: BLE001 - say it, keep ticking
            did.append(f"the main chat's session id: failed: {type(e).__name__}: {e}")
        from agentrykit import asks               # answers and needs the chats did not tell Home
        try:
            did += asks.tick(now)
        except Exception as e:  # noqa: BLE001 - say it, keep ticking
            did.append(f"answers and needs: failed: {type(e).__name__}: {e}")
        from agentrykit import fullchat           # a worker chat that ended with its context full
        try:
            did += fullchat.tick(now)
        except Exception as e:  # noqa: BLE001 - say it, keep ticking
            did.append(f"worker chats with a full context: failed: {type(e).__name__}: {e}")
        from agentrykit import offqueue           # heavy work beside the queue gets a small CPU share
        try:
            did += offqueue.tick()
        except Exception as e:  # noqa: BLE001 - say it, keep ticking
            did.append(f"heavy work outside the queue: failed: {type(e).__name__}: {e}")
        from agentrykit import loginguard as LG   # a login that ran out is said once, and once when it is back
        did += LG.tick(now.timestamp())
        from agentrykit import signins as SI   # 30 min before a web sign-in expires, one DM to refresh it
        did += SI.tick(snaps, now)
    for s in snaps:
        s["top_running"] = bool(st.get(s["key"], {}).get("running"))
    if dry_run:
        return did
    try:            # the login's usage read again every usage.read_every_min
        from agentrykit import board as B
        from agentrykit import usagewatch as UW
        UW.tick([B.kit_config(Path(s["root"])) for s in snaps if not s.get("missing")])
    except Exception as e:  # noqa: BLE001 - say it, keep ticking
        did.append(f"usage read failed: {type(e).__name__}: {e}")
    try:            # the morning digest, once a day at [home] digest_hour
        from agentrykit import digest as DG
        if DG.due(now):
            did.append(f"wrote the morning digest: {DG.build(now)[0]}")
            from agentrykit import home as H
            from agentrykit import worktime as WT
            WT.prune()
            if lines := WT.report((now - _dt.timedelta(days=1)).date()):
                H.say("Where the time went yesterday:\n" + "\n".join(lines), "ak")
    except Exception as e:  # noqa: BLE001 - say it, keep ticking
        did.append(f"digest failed: {type(e).__name__}: {e}")
    try:            # weekly_cap 0 runs the week out; at weekly_stop_pct the main chat hears it once per reset
        did += _weekly_stop_note(usage, home, now)
    except Exception as e:  # noqa: BLE001 - say it, keep ticking
        did.append(f"weekly stop note failed: {type(e).__name__}: {e}")
    CAP.write_allot(slots, usage, now)
    rows = [{k: v for k, v in s.items() if k not in ("transcript_bytes", "top_board_at", "top_pane")} for s in snaps]
    try:
        from agentrykit import web
        decisions = len(web.queue())          # what waits on the owner; Home shows the number
    except Exception:  # noqa: BLE001 - the count never stops a pass
        decisions = None
    try:
        from agentrykit import slots
        gates = slots.machine_queue()         # the machine gate queue, every project's
    except Exception:  # noqa: BLE001 - never stops a pass
        gates = None
    from agentrykit import asks
    util.atomic_write(home_dir() / "overview.json", json.dumps(
        {"at": _iso(now), "assistant_name": home.get("assistant_name", ""), "max_chats": R.home_value("max_chats"),
         "decisions": decisions, "needs": asks.open_needs(), "unanswered": asks.unanswered(),
         "usage": usage.to_json() if usage else None, "gates": gates, "projects": rows},
        indent=1, ensure_ascii=False) + "\n")
    util.atomic_write(home_dir() / "tick-state.json", json.dumps({"at": _iso(now), "projects": st}, indent=1) + "\n")
    _log(did, now)
    return did


# ---------------------------------------------------------------- the loop (the watcher's pid-file pattern)

def _pid_file() -> Path:
    d = home_dir()
    d.mkdir(parents=True, exist_ok=True)
    return d / "pid"


def running_pid() -> int | None:
    f = _pid_file()
    if not f.exists():
        return None
    fd = os.open(f, os.O_RDONLY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            try:
                return int(f.read_text().strip() or 0) or None
            except ValueError:
                return None
        fcntl.flock(fd, fcntl.LOCK_UN)
        return None
    finally:
        os.close(fd)


def _new_code(started: str, said: dict) -> bool:
    """The kit's or the add-on's code is not what this process runs, and the new code imports: the watchers'
    own check. A kit that is no clone of its own (`started` empty) moves only with its add-on."""
    from agentrykit import logins
    from agentrykit import watcher as W
    try:
        return W.restart_due(started, None, said) if started else logins.changed()
    except (OSError, subprocess.SubprocessError) as e:
        print(f"ak home tick: the check for new code failed: {e}", file=sys.stderr)
        return False


def run(interval: float | None = None, *, max_ticks: int | None = None) -> int:
    """tick, sleep, repeat. A second copy exits at once (flock on _home/pid)."""
    fd = os.open(_pid_file(), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        print("ak home tick: already running on this machine")
        return 0
    from agentrykit import watcher as W
    started, said = W.kit_head(), {}      # the kit commit this ticker runs
    again = False
    stop = {"now": False}
    old = signal.signal(signal.SIGTERM, lambda *_: stop.update(now=True))
    try:
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode())
        n = 0
        while not stop["now"]:
            try:
                tick()
            except Exception as e:  # noqa: BLE001 - keep ticking; say what broke
                print(f"ak home tick: {type(e).__name__}: {e}", file=sys.stderr)
            n += 1
            if max_ticks is not None and n >= max_ticks:
                break
            if _new_code(started, said):  # a merge, another add-on or its new code: start again on it (same pid)
                again = True
                break
            try:
                wait = interval or float(R.home().get("tick_sec", TICK_SEC))
            except (R.RegistryError, TypeError, ValueError):
                wait = TICK_SEC
            _idle(max(5.0, wait), stop)
    except KeyboardInterrupt:
        pass
    finally:
        signal.signal(signal.SIGTERM, old)
        os.ftruncate(fd, 0)
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    if again:
        sys.stdout.flush()
        sys.stderr.flush()
        os.execv(sys.executable, [sys.executable, "-m", "agentrykit.home_tick"])
    return 0


# One machine-wide ticker serves every project: a project's state dir or a worker's identity must not leak
# into it from the shell that started it (a worker's restart read one project's board for all).
CALLER_ENV = ("AGENTRYKIT_ROOT", "AGENTRYKIT_STATE_DIR", "AGENTRYKIT_ROLE", "AGENTRYKIT_NAME",
              "AGENTRYKIT_ACCOUNT", "AGENTRYKIT_TICKET")


def start(wait_sec: float = 5.0) -> str:
    from agentrykit import watcher as W
    pid = running_pid()
    if pid:
        return f"machine ticker already running (pid {pid})"
    out = home_dir() / "tick.out"
    env = dict(os.environ, PYTHONPATH=W._kit_path())
    for k in CALLER_ENV:
        env.pop(k, None)
    with out.open("a") as fh:
        p = subprocess.Popen([sys.executable, "-m", "agentrykit.home_tick"], cwd=str(Path.home()), env=env,
                             stdin=subprocess.DEVNULL, stdout=fh, stderr=fh, start_new_session=True)
    end = time.monotonic() + wait_sec
    while time.monotonic() < end:
        if running_pid() == p.pid:
            return f"started the machine ticker (pid {p.pid})"
        if p.poll() is not None:
            return f"machine ticker exited at once (code {p.returncode}); see {out}"
        time.sleep(0.05)
    return f"started the machine ticker (pid {p.pid}), not confirmed yet"


def stop(wait_sec: float = 10.0) -> str:
    """Stop the loop by the pid it recorded (never by pattern). Closing Home calls this."""
    pid = running_pid()
    if not pid:
        return "machine ticker not running"
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return "machine ticker not running"
    end = time.monotonic() + wait_sec
    while time.monotonic() < end:
        if not running_pid():
            return f"stopped the machine ticker (pid {pid})"
        time.sleep(0.05)
    return f"machine ticker (pid {pid}) did not stop within {wait_sec:g}s"


def status_text() -> str:
    pid = running_pid()
    try:
        ov = json.loads((home_dir() / "overview.json").read_text())
    except (OSError, ValueError):
        ov = {}
    lines = [f"machine ticker {'running (pid %d)' % pid if pid else 'not running'}; last pass {ov.get('at', 'never')}"]
    for r in ov.get("projects", []):
        if r.get("missing"):
            lines.append(f"  {r['name']}: missing")
            continue
        lines.append(f"  {r['name']}: {r['priority']}{' paused' if r.get('paused') else ''} · queued {r.get('queued', 0)}"
                     f" · workers {r.get('workers', 0)}/{r.get('allot', 0)} · top chat "
                     f"{'up' if r.get('top_running') else 'down'}")
    log = home_dir() / "tick.log"
    if log.exists():
        lines += ["  " + x for x in log.read_text().splitlines()[-5:]]
    return "\n".join(lines)


UNIT = "agentrykit-home.service"


def unit_text() -> str:
    kit = Path(__file__).resolve().parent.parent
    return ("[Unit]\nDescription=AgentryKit machine ticker (every registered project)\n\n"
            + util.unit_service(f"{sys.executable} -m agentrykit.home_tick", {"PYTHONPATH": str(kit)})
            + "\n[Install]\nWantedBy=default.target\n")


def write_unit(dest_dir: Path | None = None) -> Path:
    d = dest_dir or util.xdg_config_home() / "systemd" / "user"
    d.mkdir(parents=True, exist_ok=True)
    f = d / UNIT
    f.write_text(unit_text())
    return f


def ensure_running() -> str:
    """Start the loop in the background unless it runs already; one status line (Home calls this)."""
    return start()


def _cmd(a) -> int:
    try:
        if a.action == "unit":
            f = write_unit()
            print(f"wrote {f}\nstart it with: systemctl --user daemon-reload && systemctl --user enable --now {f.name}")
            return 0
        if a.action == "run":
            if a.once or a.dry_run:
                print("\n".join(tick(dry_run=a.dry_run)) or "nothing to do")
                return 0
            return run(a.interval)
        if a.action == "start":
            print(start())
            return 0 if running_pid() else 1
        if a.action == "stop":
            msg = stop()
            print(msg)
            return 1 if "did not stop" in msg else 0
        print(status_text())
        return 0
    except R.RegistryError as e:
        print(f"ak home: {e}", file=sys.stderr)
        return 2


def register_home(hsub) -> None:
    """Add `tick` and `unit` to the `ak home` verb group (hsub = its subparsers)."""
    p = hsub.add_parser("tick", help="the machine ticker over every registered project (allotment, start, idle close)")
    p.add_argument("action", nargs="?", default="run", choices=("run", "start", "stop", "status"),
                   help="run (the loop, foreground; default), start/stop (background, pid file), status")
    p.add_argument("--once", action="store_true", help="one pass, print what it did")
    p.add_argument("--dry-run", action="store_true", help="one pass, print what it would do, change nothing")
    p.add_argument("--interval", type=float, default=None, help="seconds between passes (home.tick_sec, 30)")
    p.set_defaults(func=_cmd)
    q = hsub.add_parser("unit", help="write a systemd user unit that runs the machine ticker")
    q.set_defaults(func=_cmd, action="unit")


if __name__ == "__main__":
    util.tighten_umask()
    sys.exit(run())
