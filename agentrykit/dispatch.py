"""Dispatch: start a fresh worker chat for each queued ticket the caps allow.

    ak dispatch [--role developer] [--dry-run] [--json]
    ak dispatch --mark-limited ~/.claude --until 2026-11-11T14:00   # the Claude login hit its limit
    ak dispatch --clear-limited ~/.claude

One pass, then exit; the watcher (or `ak retire`) runs it again. The decider (`decide`) is pure and
tested on its own. Inputs: queued tickets, running workers, role caps, the global `limits.max_chats`,
free memory against `limits.mem_floor_gb`, whether the Claude login is marked limited, and the gate's throughput
(CRITIQUE 3: never more gated chats than the gate can merge). Outputs: start and requeue actions.

Each start claims the ticket, writes a TICKET PACKET (ticket + checkpoint + latest notes + the role's
brief + the paths the ticket names) to <state>/packets/T-n.md and launches the chat with that packet as
its first message, so the worker starts lean and never has to look for its brief (CRITIQUE 2).
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as _dt
import fcntl
import functools
import json
import math
import os
import re
from dataclasses import dataclass, field, asdict, replace
from pathlib import Path

from agentrykit import board as B
from agentrykit import logins

THROUGHPUT_WINDOW_H = 6
THROUGHPUT_MIN_SAMPLES = 3
RESTART_BACKOFF_SEC = 60        # wait after a dead or failed start: 60 s, doubling with each one in a row
RESTART_BACKOFF_MAX_SEC = 900
START_DEATH_SEC = 300           # a chat gone this soon after its claim died at start: its login rests
LOGIN_REST_MAX_SEC = 1800
LOGIN_DEATH_EXPIRY_SEC = 6 * 3600   # deaths this old no longer count: the login's row starts again at one
LIMIT_DEFAULT_MIN = 60          # a limit screen with no reset time on it: try again after this
LIMIT_SCREEN_LINES = 15         # only the bottom of a pane is read for the limit screen


@dataclass
class Action:
    act: str                 # start | requeue | limited | skip | alert (a plugin hook misbehaved; reason says how)
                             # | preempt (checkpoint and close this worker to make room for a P0; reason names it)
    ticket: str = ""
    role: str = ""
    account: str = ""        # start: the Claude config dir it runs on. requeue: the one whose chat died at start
                             # (it rests). limited: the one at its usage limit (reason = until)
    model: str = ""
    effort: str = ""
    name: str = ""
    reason: str = ""
    pane: str = ""           # limited: the chat showing the limit screen


@dataclass
class Running:
    ticket: str
    role: str
    account: str = ""
    pane: str = ""


@dataclass
class Inputs:
    queued: list[dict]
    in_progress: list[dict]
    running: list[Running]
    cfg: dict
    limited: dict[str, str] = field(default_factory=dict)   # Claude config dir -> limited until (iso)
    mem_free_gb: float | None = None
    history: list[dict] = field(default_factory=list)       # all tickets, for throughput
    now: _dt.datetime | None = None
    live_panes: set[str] | None = None                       # None = can't tell (no tmux): requeue nothing
    cap_bonus: object | None = None                          # a plugin's plugin_api.CapBonus, clamped by limits.plugin_cap_bonus_max
    shipped: set[str] = field(default_factory=set)            # review tickets already on main (wait only for a release)
    spend_usd: float | None = None                          # today's estimated spend (budget.daily_usd_max); None = unknown
    allot: int | None = None                                 # this project's slots from a fresh _home/allot.json; None = none
    resting: dict[str, str] = field(default_factory=dict)   # Claude config dir -> resting until (iso): its chats died at start
    limit_screens: dict[str, str] = field(default_factory=dict)   # pane -> limited until (iso): it shows the limit screen
    paused: bool = False                                     # `ak projects pause` (the registry row): start nothing
    boot: str = ""                                           # this boot (util.boot_id); "" = can't tell
    login: object = None                                     # what logins.look() saw this pass (logins.pick reads it)
    retired: set[str] = field(default_factory=set)           # in-progress tickets whose chat ran `ak retire` (clean exit)
    preempting: dict[str, str] = field(default_factory=dict) # worker ticket -> the P0 it is closing for (recent)
    signins_dead: dict[str, str] = field(default_factory=dict)   # needed sign-in (dispatch.browser_signins) -> why not live


# ---------------------------------------------------------------- the pure decider
def worker_name(cfg: dict, role: str, tid: str) -> str:
    proj = cfg.get("project", {}).get("name") or "project"
    return f"{proj} {role.capitalize()} · {tid}"


def model_for(cfg: dict, role: str, ticket: dict) -> tuple[str, str]:
    r = cfg.get("roles", {}).get(role, {})
    model = ticket.get("model") or r.get("model") or "opus"
    effort = r.get("effort") or "medium"
    m = cfg.get("models", {})
    if ticket.get("model") and ticket["model"] != r.get("model") and ticket["model"] == m.get("clear_ticket_model", "sonnet"):
        effort = m.get("clear_ticket_effort") or "high"
    return model, effort


def _status_time(t: dict, to: tuple[str, ...]) -> _dt.datetime | None:
    for n in t.get("notes") or []:
        m = re.match(r"status \S+ -> (\S+)$", n.get("text", ""))
        if m and m.group(1) in to:
            return B.parse_time(n["at"])
    return None


def throughput_cap(history: list[dict], role: str, now: _dt.datetime, rate: float | None = None) -> int | None:
    """Chats the gate can keep busy: merges/hour x median hours per ticket, +1 slack.

    `rate` (limits.gate_merges_per_hour) overrides the measured rate; without enough history the
    median ticket time is taken as 1 hour. None = too little data to limit anything.
    """
    durations, recent = [], 0
    for t in history:
        if t.get("role") != role or not t.get("claim"):
            continue
        end = _status_time(t, ("review", "done"))
        if not end:
            continue
        start = B.parse_time(t["claim"]["at"])
        if end > start:
            durations.append((end - start).total_seconds() / 3600)
        if now - end <= _dt.timedelta(hours=THROUGHPUT_WINDOW_H):
            recent += 1
    enough = len(durations) >= THROUGHPUT_MIN_SAMPLES
    if rate is None:
        if not enough or not recent:
            return None
        rate = recent / THROUGHPUT_WINDOW_H
    durations.sort()
    median = durations[len(durations) // 2] if enough else 1.0
    return max(1, math.ceil(rate * median) + 1)


def is_gated(cfg: dict, role: str) -> bool:
    """A role whose tickets land through the gate (`ak merge`): it works in a ticket worktree and its
    chats are capped by gate throughput. `roles.<r>.gated`, default true for the developer role only."""
    return bool(cfg.get("roles", {}).get(role, {}).get("gated", role == "developer"))


REVIEW_BACKLOG_MAX = 6      # the default of limits.review_backlog_max (config.SCHEMA)
_SHIPS_IN = re.compile(r"\bships in v?\d", re.IGNORECASE)


def waits_for_release(t: dict, shipped: set[str] | None = None) -> bool:
    """A review ticket whose work is already on main waits only for the owner's release, so it is not
    part of the review backlog: its merge was seen (`shipped`, from gather) or a note says 'ships in <version>'."""
    return t.get("id") in (shipped or set()) or any(_SHIPS_IN.search(str(n.get("text", "")))
                                                   for n in t.get("notes") or [] if isinstance(n, dict))


def role_cap(cfg: dict, role: str, inp: Inputs) -> tuple[int, str]:
    r = cfg.get("roles", {}).get(role)
    if r is None:
        return 0, f"role {role!r} is not in the config"
    if r.get("kind", "team") != "team":
        return 0, f"{role} is a solo role (started from the cockpit, not per ticket)"
    cap = int(r.get("cap", 1))
    if inp.cap_bonus is not None:
        cap += int(dict(inp.cap_bonus.roles or {}).get(role, 0))
    why = f"{role} cap {cap} reached"
    limits = cfg.get("limits", {})
    backlog = int(limits.get("review_backlog_max", REVIEW_BACKLOG_MAX) or 0)
    if backlog > 0 and is_gated(cfg, role):
        waiting = sum(1 for t in inp.history or [] if t.get("role") == role and t.get("status") == "review"
                      and not waits_for_release(t, inp.shipped))
        if waiting >= backlog:
            return 0, (f"{waiting} in review for {role} (limits.review_backlog_max {backlog}): "
                       f"review or merge them before more start (merged ones waiting for a release don't count)")
    if is_gated(cfg, role) and limits.get("throughput_cap", True):
        rate = limits.get("gate_merges_per_hour")
        tp = throughput_cap(inp.history, role, inp.now or _dt.datetime.now().astimezone(),
                            float(rate) if rate else None)
        if tp is not None and tp < cap:
            cap, why = tp, f"gate throughput allows {tp} {role} chat(s)"
    return cap, why


def _until(table: dict[str, str], key: str, now: _dt.datetime) -> _dt.datetime | None:
    """The time `key` is held until, when that is still ahead."""
    try:
        t = B.parse_time(table[key])
    except (KeyError, TypeError, ValueError):
        return None
    return t if t > now else None


# ---------------------------------------------------------------- restarts
_FAILED_START = ("requeued: launch failed:", "requeued: its chat ")
REBOOT = "lost in a reboot"
RETIRED = "retired itself"     # the chat ran `ak retire` with the ticket still in progress: a clean end
_REBOOT_NOTE = f"requeued: {REBOOT}"


def lost_in_reboot(t: dict, boot: str) -> bool:
    """Claimed under an earlier boot of this machine: its chat is gone whatever tmux says now. A claim from
    before boot ids were recorded, or a machine that can't tell, falls back to the pane check."""
    was = (t.get("claim") or {}).get("boot") or ""
    return bool(boot and was and was != boot)


def chat_gone(t: dict, live: set[str] | None, boot: str) -> bool:
    """In progress, but its chat is not running: lost in a reboot, or its pane is gone (what doctor's stuck check
    asks). A ticket a person took, or one with no pane recorded (`ak do`), is never "gone"."""
    pane = (t.get("claim") or {}).get("pane")
    return t["status"] == "in-progress" and (lost_in_reboot(t, boot) or bool(pane) and pane not in (live or set()))


def reboots(t: dict) -> int:
    """Reboots in a row that took this ticket's chat (they are not the ticket's fault, so they never count
    as restarts; but work that keeps going down with the machine stops at limits.max_restarts)."""
    n = 0
    for note in reversed(t.get("notes") or []):
        text = note.get("text", "")
        if text.startswith(_REBOOT_NOTE):
            n += 1
        elif text.startswith(("requeued", "added", "status blocked ->")):
            break
    return n


LOOPING_FROM = 2     # one dead start is a bad start; from the second in a row a ticket is "looping"


def restarts(t: dict) -> tuple[int, _dt.datetime | None]:
    """(dead or failed starts in a row, when the last one was). Only someone putting the ticket back in the
    queue (a handover, the lead's answer) or unblocking it ends the row; a worker's notes do not, so a chat
    that dies after some work is counted too."""
    n, last = 0, None
    for note in reversed(t.get("notes") or []):
        text = note.get("text", "")
        if text.startswith(_REBOOT_NOTE):
            continue                     # the machine went down, not the chat: neither counts nor ends the row
        if note.get("by") == "dispatch" and text.startswith(_FAILED_START):
            n += 1
            if last is None:
                try:
                    last = B.parse_time(note["at"])
                except (KeyError, TypeError, ValueError):
                    pass
        elif text.startswith(("requeued", "added", "status blocked ->")):
            break
    return n, last


def _backoff(n: int, base: float, most: float) -> _dt.timedelta:
    return _dt.timedelta(seconds=min(base * 2 ** (n - 1), most))


def next_try(t: dict, now: _dt.datetime) -> _dt.datetime | None:
    """When a ticket whose chat died may start again; None = now."""
    n, last = restarts(t)
    if not n or last is None:
        return None
    at = last + _backoff(n, RESTART_BACKOFF_SEC, RESTART_BACKOFF_MAX_SEC)
    return at if at > now else None


def _died_at_start(t: dict, now: _dt.datetime) -> bool:
    try:
        return (now - B.parse_time(t["claim"]["at"])).total_seconds() < START_DEATH_SEC
    except (KeyError, TypeError, ValueError):
        return False


# ---------------------------------------------------------------- the usage-limit screen
_LIMIT_WORDS = re.compile(r"usage limit reached|(?:hit|reached) your (?:\w+[- ])?limit|"
                          r"(?:5-hour|session|weekly|daily|opus) limit reached", re.I)
_WAITS_ITSELF = re.compile(r"continuing (?:automatically|shortly)", re.I)     # Claude Code goes on after the reset
_LIMIT_RESET = re.compile(r"\breset(?:s|ting)?(?: at| on)?\s+(?:(?P<mon>[A-Z][a-z]{2})\w*\s+(?P<day>\d{1,2}),?\s*(?:at\s+)?)?"
                          r"(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ap>am|pm)\b", re.I)
_RESULT = re.compile(r"^ {0,2}(?:⏺|●|⎿)")
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")


def limit_screen(text: str, now: _dt.datetime) -> str | None:
    """The bottom of a chat's pane shows Claude's usage-limit screen -> limited until (iso), else None.
    The reset time is read off the screen ("resets 3pm", "reset at 11:30am", "resets Jan 14, 9am", in the
    machine's time); without one the login is tried again after LIMIT_DEFAULT_MIN."""
    tail = "\n".join([ln for ln in (text or "").splitlines() if ln.strip()][-LIMIT_SCREEN_LINES:])
    if not _LIMIT_WORDS.search(tail) or "esc to interrupt" in tail:   # mid-turn: the notice is an old one
        return None
    results = [ln for ln in tail.splitlines() if _RESULT.match(ln)]
    if results and not _LIMIT_WORDS.search(results[-1]) and not _LIMIT_WORDS.search(tail.split(results[-1])[-1]):
        return None             # the notice is quoted above a later result (a chat discussing limits), not the last word
    until = now + _dt.timedelta(minutes=LIMIT_DEFAULT_MIN)
    m = _LIMIT_RESET.search(tail)
    if m:
        hour = int(m["h"]) % 12 + (12 if m["ap"].lower() == "pm" else 0)
        try:
            at = now.replace(hour=hour, minute=int(m["m"] or 0), second=0, microsecond=0)
            if m["mon"] and m["mon"].lower() in _MONTHS:
                at = at.replace(month=_MONTHS.index(m["mon"].lower()) + 1, day=int(m["day"]))
                if at <= now:
                    at = at.replace(year=at.year + 1)
            elif at <= now:
                at += _dt.timedelta(days=1)
            until = at
        except ValueError:
            pass
    return until.isoformat()


def waits_itself(text: str) -> bool:
    """The chat waits for its usage limit's reset and then goes on by itself."""
    return bool(_WAITS_ITSELF.search("\n".join([ln for ln in text.splitlines() if ln.strip()][-LIMIT_SCREEN_LINES:])))


def limit_screens(workers: list[dict], now: _dt.datetime, capture=None) -> dict[str, str]:
    """pane -> limited until, for the worker chats (tmux panes only) that show the limit screen. One that waits for the
    reset and then goes on by itself is left alone: closed, it would lose what it knows."""
    if capture is None:
        from agentrykit import launch as L

        def capture(pane: str) -> str:
            return L.tmux("capture-pane", "-p", "-t", pane, check=False)
    out = {}
    for w in workers:
        pane = w.get("pane", "")
        if not pane.startswith("%"):
            continue
        try:
            text = capture(pane)
            until = limit_screen(text, now)
            if until and waits_itself(text):
                continue
        except Exception:  # noqa: BLE001 - no tmux, a pane that just went: nothing to read
            continue
        if until:
            out[pane] = until
    return out


def decide(inp: Inputs) -> list[Action]:
    cfg, now = inp.cfg, inp.now or _dt.datetime.now().astimezone()
    acts: list[Action] = []
    running = list(inp.running)

    # 0. a chat at the usage-limit screen: its login is limited, its ticket goes back in the queue
    if inp.limit_screens:
        limited = dict(inp.limited)
        for r in inp.running:
            until = inp.limit_screens.get(r.pane) if r.pane else None
            if until:
                acts.append(Action("limited", r.ticket, r.role, r.account, reason=until, pane=r.pane))
                limited[r.account] = until
                running.remove(r)
        inp = replace(inp, limited=limited)

    # 1. tickets whose chat is gone go back in the queue (execute counts them toward limits.max_restarts)
    if inp.live_panes is not None:
        for t in inp.in_progress:
            claim = t.get("claim") or {}
            pane = claim.get("pane")
            if lost_in_reboot(t, inp.boot):
                # pane ids start again from %0 after a reboot, so a live pane with its id may be another chat
                acts.append(Action("requeue", t["id"], t["role"], "", reason=f"{REBOOT}: its chat ({t.get('owner')})"))
                running = [r for r in running if r.ticket != t["id"]]
            elif pane and pane not in inp.live_panes and t["id"] in inp.retired:
                # it ended on our SIGTERM after its own `ak retire`: not a death, nothing to count
                acts.append(Action("requeue", t["id"], t["role"], "",
                                   reason=f"{RETIRED}: its chat ({t.get('owner')}) ran `ak retire`"))
                running = [r for r in running if r.ticket != t["id"]]
            elif pane and pane not in inp.live_panes:
                acct = claim.get("account") or ""
                acts.append(Action("requeue", t["id"], t["role"], acct if _died_at_start(t, now) else "",
                                   reason=f"its chat ({t.get('owner')}) is gone"))
                running = [r for r in running if r.ticket != t["id"]]

    # 2. starts, P0 first then oldest, across roles
    limits = cfg.get("limits", {})
    max_chats = int(limits.get("max_chats", 16))
    if inp.allot is not None:          # the machine budget (capacity.allot); 0 = a window is at its target
        max_chats = min(max_chats, inp.allot)
    base_max = max_chats
    if inp.cap_bonus is not None and max_chats > 0:
        max_chats += int(inp.cap_bonus.max_chats or 0)
    floor = float(limits.get("mem_floor_gb", 0) or 0)
    counts: dict[str, int] = {}
    for r in running:
        counts[r.role] = counts.get(r.role, 0) + 1
    caps: dict[str, tuple[int, str]] = {}
    base_caps: dict[str, int] = {}
    from agentrykit.budget import daily_cap, stop_reason
    over = stop_reason(daily_cap(cfg), inp.spend_usd)
    hold_sec = 60 * float(cfg.get("dispatch", {}).get("priority_hold_min", 10) or 0)
    held: list[tuple[int, str, str, str]] = []     # (priority, id, role, why) of a briefly blocked ticket

    def hold(t: dict, why: str, since: str | None) -> None:
        """A higher-priority ticket blocked for a moment keeps its slot from lower ones for priority_hold_min
        (or a P1 waiting for a browser loses the only slot to a P2 seconds after its requeue)."""
        try:
            fresh = (now - B.parse_time(since or "")).total_seconds() < hold_sec
        except (TypeError, ValueError):
            fresh = False
        if fresh:
            held.append((B.queue_key(t)[0], t["id"], t["role"], why))

    ip = {x["id"]: x for x in inp.in_progress}
    pending = dict(inp.preempting)

    def make_room(t: dict, role_only: bool) -> bool:
        """A P0 at the cap asks the lowest-priority, most recently started worker (P1/P2, never a P0) to
        checkpoint and close; its ticket goes back in the queue and resumes after. One at a time per P0
        (without it a P0 can sit behind a full row of P1/P2 chats)."""
        if B.queue_key(t)[0] != 0:
            return False
        closing = [w for w, p0 in pending.items() if p0 == t["id"]]
        if closing:
            acts.append(Action("skip", t["id"], t["role"], reason=f"making room: {closing[0]} is checkpointing "
                                                                  "and closing for this P0"))
            return True
        cands = [r for r in running if r.pane and r.ticket in ip and r.ticket not in pending
                 and B.queue_key(ip[r.ticket])[0] > 0 and (not role_only or r.role == t["role"])]
        if not cands:
            return False
        v = max(cands, key=lambda r: (B.queue_key(ip[r.ticket])[0], (ip[r.ticket].get("claim") or {}).get("at", "")))
        pr = ip[v.ticket].get("priority") or "P1"
        acts.append(Action("preempt", v.ticket, v.role, v.account, pane=v.pane,
                           reason=f"room for P0 {t['id']}: {v.ticket} ({pr}, the most recently started at the "
                                  "lowest priority) checkpoints, closes and goes back in the queue"))
        acts.append(Action("skip", t["id"], t["role"], reason=f"making room: {v.ticket} checkpoints and closes for this P0"))
        pending[v.ticket] = t["id"]
        return True

    for t in sorted(inp.queued, key=B.queue_key):
        role = t["role"]
        if inp.paused:
            acts.append(Action("skip", t["id"], role, reason="this project is paused (`ak projects resume` starts it again)"))
            continue
        if over:
            acts.append(Action("skip", t["id"], role, reason=over))
            continue
        wait = next_try(t, now)
        if wait:
            acts.append(Action("skip", t["id"], role, reason=f"backing off: its chat died or failed to start "
                                                             f"{restarts(t)[0]} time(s) in a row; next try {wait:%H:%M:%S}"))
            continue
        if any(r.ticket == t["id"] for r in running):
            # requeued while its chat is still closing (a handover or a tool grant): never two chats on one ticket
            acts.append(Action("skip", t["id"], role, reason="its previous chat is still running"))
            hold(t, "its previous chat is still closing", t.get("updated"))
            continue
        if role not in caps:
            caps[role] = role_cap(cfg, role, inp)
            base_caps[role] = role_cap(cfg, role, replace(inp, cap_bonus=None))[0] if inp.cap_bonus else caps[role][0]
        cap, why = caps[role]
        if len(running) >= max_chats:
            if not make_room(t, counts.get(role, 0) >= cap):
                acts.append(Action("skip", t["id"], role, reason=f"max_chats {max_chats} reached"))
            continue
        above = [h for h in held if h[0] < B.queue_key(t)[0]]
        mine = [h for h in above if h[2] == role]
        if above and (len(running) + len(above) >= max_chats or counts.get(role, 0) + len(mine) >= cap):
            h = above[0]
            acts.append(Action("skip", t["id"], role, reason=f"keeps the slot free for {h[1]} (higher priority; {h[3]}) "
                                                             f"for up to {hold_sec / 60:g} min "
                                                             "(dispatch.priority_hold_min)"))
            continue
        if inp.mem_free_gb is not None and inp.mem_free_gb < floor:
            acts.append(Action("skip", t["id"], role, reason=f"free memory {inp.mem_free_gb:.1f} GB < floor {floor:g} GB"))
            continue
        if counts.get(role, 0) >= cap:
            if not make_room(t, True):
                acts.append(Action("skip", t["id"], role, reason=why))
            continue
        model, effort = model_for(cfg, role, t)
        cannot = logins.get().cannot_run(cfg, t)
        if cannot:
            acts.append(Action("skip", t["id"], role, reason=cannot))
            continue
        if t.get("needs_browser") and inp.signins_dead:   # a web sign-in it needs is not live: hold it
            site, why = next(iter(inp.signins_dead.items()))
            from agentrykit import signins as SI
            acts.append(Action("skip", t["id"], role, reason=f"waits for sign-in {site}: {why} ({SI.fix(site)})"))
            hold(t, f"waits for sign-in {site}", t.get("needs_browser_at") or t.get("updated"))
            continue
        over_cap = counts.get(role, 0) >= base_caps[role] or len(running) >= base_max
        acct, why_not, model = logins.get().pick(inp, t, role, model, effort, running, now, acts, over_cap)
        if acct is None:
            acts.append(Action("skip", t["id"], role, reason=why_not))
            continue
        acts.append(Action("start", t["id"], role, acct, model, effort, worker_name(cfg, role, t["id"])))
        running.append(Running(t["id"], role, acct))
        counts[role] = counts.get(role, 0) + 1
    return acts


# ---------------------------------------------------------------- ticket packet
_PATHLIKE = re.compile(r"(?<![\w/.-])((?:[\w.-]+/)+[\w.-]+|[\w-]+\.(?:md|py|ts|tsx|js|json|toml|go|rs|java|sh|yml|yaml))(?![\w/])")


def referenced_paths(root: Path, text: str, limit: int = 12) -> list[str]:
    out = []
    for m in _PATHLIKE.finditer(text or ""):
        p = m.group(1).rstrip(".,;:)")
        if p not in out and (root / p).exists():
            out.append(p)
        if len(out) >= limit:
            break
    return out


def _owner_answer(t: dict) -> list[str]:
    """The owner's signed answer, first in the packet: a worker restarted after a block reads it before
    anything else, instead of asking again."""
    from agentrykit import web
    d = t.get("decision")
    if not d or not web.decision_ok(t):
        return []
    what = {"reply": "answered", "approve": "approved", "reject": "rejected"}.get(d.get("verdict"), d.get("verdict"))
    return ["", f"== THE OWNER {str(what).upper()} THIS TICKET ({d.get('at', '')}) ==",
            (d.get("text") or "(no text)"),
            "Act on this first; the question is answered, do not ask it again."
            + (" Fix what it says, then send it back for review." if d.get("verdict") == "reject" else "")]


def build_packet(root: Path, cfg: dict, t: dict, name: str, notes: int = 6, worktree: Path | None = None) -> str:
    role = t["role"]
    cap = int(cfg.get("budget", {}).get("brief_tokens_max", 2000)) * 4  # ~4 bytes a token
    parts = [f"You are {name}, started for ticket {t['id']}. The ticket is claimed for you; this packet is your "
             f"start: do not re-read the ticket or look for your brief. Follow your role's ticket steps from step 2.",
             *_owner_answer(t), "", "== TICKET ==", B.render_ticket(t, notes=notes)]
    if worktree:
        from agentrykit._ccommon import ticket_branch
        parts += ["", f"Worktree: {worktree}  Branch: {ticket_branch(t['id'])}  (you are already in it; work only here)"]
    if t.get("checkpoint"):
        parts += ["", "RESTART: a checkpoint exists. Resume from it; read only what it names. Do not redo finished work."]
    from agentrykit.launch import role_tools
    if role_tools(cfg, role):
        parts += ["", f"Need a tool you were not started with? Don't fail the ticket: commit, then `ak tools ask {t['id']} "
                      f"<Tool> --why \"...\" --checkpoint \"done X; next Y\"` and `ak retire`; you restart with the answer."]
    brief = root / ".agentrykit" / "briefs" / f"{role}.md"
    if brief.is_file():
        text = brief.read_text()
        if len(text.encode()) > cap:
            text = text.encode()[:cap].decode(errors="ignore") + f"\n[brief cut at {cap} bytes; `ak doctor` flags it]"
        parts += ["", f"== BRIEF ({brief.relative_to(root)}) ==", text.strip()]
    try:
        from agentrykit.roles import ticket_prefs
        prefs = ticket_prefs(t)
    except ImportError:
        prefs = []
    if prefs:
        parts += ["", "== FOR THIS TICKET (wins over your role brief; its Safety section still applies) ==", *prefs]
    paths = referenced_paths(root, f"{t.get('scope', '')}\n{t.get('details', '')}")
    if paths:
        parts += ["", "== FILES THE TICKET NAMES (read only the parts you need) ==", *[f"- {p}" for p in paths]]
    rules = root / ".agentrykit" / "rules.md"
    if rules.is_file():
        parts += ["", "Rules: `.agentrykit/rules.md`, read by number when you need one, never whole."]
    sub = cfg.get("limits", {}).get("subagents_per_ticket")
    if sub is not None:
        parts += [f"Sub-agents: at most {sub} for this ticket."]
    return "\n".join(parts) + "\n"


def write_packet(state: Path, tid: str, text: str) -> Path:
    d = state / "packets"
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{tid}.md"
    p.write_text(text)
    return p


# ---------------------------------------------------------------- side effects
def mem_free_gb() -> float | None:
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) / 1048576
    except OSError:
        pass
    return None  # macOS/unknown: no memory check


def limited_file(state: Path) -> Path:
    return state / logins.get().limits_file


def load_limited(state: Path) -> dict[str, str]:
    f = limited_file(state)
    try:
        return {k: v.get("limited_until", "") for k, v in json.loads(f.read_text()).items() if v.get("limited_until")}
    except (OSError, json.JSONDecodeError, AttributeError):
        return {}


def mark_limited(state: Path, account: str, until: str | None) -> None:
    f = limited_file(state)
    state.mkdir(parents=True, exist_ok=True)
    try:
        data = json.loads(f.read_text())
    except (OSError, json.JSONDecodeError):
        data = {}
    if until:
        B.parse_time(until)
        row = data.get(account) if isinstance(data.get(account), dict) else {}
        data[account] = {**row, "limited_until": until}
    else:
        data.pop(account, None)
    f.write_text(json.dumps(data, indent=1) + "\n")


def _login_rows(state: Path) -> dict:
    try:
        data = json.loads(limited_file(state).read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    return {k: v for k, v in data.items() if isinstance(v, dict)} if isinstance(data, dict) else {}


def note_death(state: Path, account: str, now: _dt.datetime) -> None:
    """A chat on this login died at start: one more in its row, so it rests longer."""
    data = _login_rows(state)
    row = data.setdefault(account, {})
    try:
        stale = now - B.parse_time(row["last_death"]) > _dt.timedelta(seconds=LOGIN_DEATH_EXPIRY_SEC)
    except (KeyError, TypeError, ValueError):
        stale = False
    row["deaths"] = 1 if stale else int(row.get("deaths") or 0) + 1
    row["last_death"] = now.isoformat(timespec="seconds")
    state.mkdir(parents=True, exist_ok=True)
    limited_file(state).write_text(json.dumps(data, indent=1) + "\n")


def clear_deaths(state: Path, dirs) -> None:
    """A chat on these config dirs outlived its start: the login is healthy again."""
    data = _login_rows(state)
    hit = [a for a in dirs if data.get(a, {}).get("deaths")]
    if not hit:
        return
    for a in hit:
        data[a].pop("deaths", None)
        data[a].pop("last_death", None)
        if not data[a]:
            del data[a]
    limited_file(state).write_text(json.dumps(data, indent=1) + "\n")


def load_resting(state: Path, now: _dt.datetime) -> dict[str, str]:
    """Claude config dir -> resting until (iso): 60 s after one chat died at start, doubling with each in a row."""
    out = {}
    for a, row in _login_rows(state).items():
        try:
            until = B.parse_time(row["last_death"]) + _backoff(int(row["deaths"]), RESTART_BACKOFF_SEC, LOGIN_REST_MAX_SEC)
        except (KeyError, TypeError, ValueError):
            continue
        if until > now:
            out[a] = until.isoformat()
    return out


@contextlib.contextmanager
def dispatch_lock(state: Path):
    d = state / "locks"
    d.mkdir(parents=True, exist_ok=True)
    with open(d / "dispatch.lock", "a+") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def gather(root: Path, cfg: dict, state: Path, role: str | None = None) -> Inputs:
    from agentrykit import launch as L
    from agentrykit import util
    board = B.Board(state)
    tickets = board.all()
    workers = L.running_workers(cfg)
    live = L.live_panes(cfg)
    queued = [t for t in board.queued() if not role or t["role"] == role]
    now = _dt.datetime.now().astimezone()
    in_progress = [t for t in tickets if t["status"] == "in-progress"]
    # a login with a chat that outlived its start is healthy again
    claims = {t["id"]: t for t in in_progress}
    clear_deaths(state, {w.get("account", "") for w in workers
                         if w.get("account") and w["ticket"] in claims and not _died_at_start(claims[w["ticket"]], now)})
    inp = Inputs(queued=queued, in_progress=in_progress,
                 running=[Running(w["ticket"], w["role"], w.get("account", ""), w["pane"]) for w in workers],
                 cfg=cfg, limited=load_limited(state), mem_free_gb=mem_free_gb(), history=tickets,
                 live_panes=live, resting=load_resting(state, now), limit_screens=limit_screens(workers, now),
                 boot=util.boot_id())
    inp.login = logins.get().look(root, cfg, now)
    inp.shipped = shipped_reviews(root, cfg, tickets)
    inp.retired = L.retired_by_self(state, in_progress)
    inp.preempting = _preempting(state, {t["id"] for t in in_progress}, now)
    if any(t.get("needs_browser") for t in queued):
        from agentrykit import signins as SI
        inp.signins_dead = SI.dead(SI.needed(cfg))
    from agentrykit import budget
    if budget.daily_cap(cfg):
        inp.spend_usd = budget.spend_today(root, cfg, state, max_age=budget.OTHERS_SECONDS)
    from agentrykit import capacity as CAP
    inp.allot = CAP.read_allot(util.project_id(root), now)
    if inp.allot is not None and not _ticker_alive():
        inp.allot = None                # a file the ticker wrote before it died is not an order
    me = _registered(root)
    if me is not None:
        inp.paused = me.paused          # read here, not only by the ticker
        if inp.allot is None:           # no ticker running: work the machine budget out ourselves
            inp.allot = _own_allot(me.key, now)
    from agentrykit import plugin_api as PA
    if PA.registry_path().is_file() and not PA.plugins_disabled():
        inp.cap_bonus = PA.clamp_bonus(PA.bonus_hook(root, inp), cfg)
    return inp


def _ticker_alive() -> bool:
    try:
        from agentrykit import home_tick as HT
        return HT.running_pid() is not None
    except Exception:  # noqa: BLE001 - cannot tell: trust the file, as before
        return True


def _registered(root: Path):
    """This project's row in the machine registry (priority, paused); None = not registered or unreadable."""
    try:
        from agentrykit import registry as R
        if not R.exists():
            return None
        main = R._main_root(root)
        return next((p for p in R.load() if p.root == main), None)
    except Exception:  # noqa: BLE001 - a broken registry must not stop a project's own dispatch
        return None


def _own_allot(key: str, now: _dt.datetime) -> int | None:
    """This project's share of the machine budget, worked out here because no fresh allot.json exists
    (the ticker is not running). The same sum the ticker does; None = could not tell."""
    try:
        from agentrykit import capacity as CAP, home_tick as HT, registry as R
        demands, rows = [], []
        for p in R.load():
            if p.missing:
                continue
            cfg = B.kit_config(p.root)
            waits = B.board_for(p.root, cfg).queued()
            demands.append(CAP.Demand(id=p.key, priority=p.priority, queued=len(waits), running=HT._workers(p.root, cfg),
                                      urgent=any(t.get("priority") in ("P0", "P1") for t in waits),
                                      paused=p.paused, own_max_chats=int(cfg.get("limits", {}).get("max_chats", 16) or 16)))
            rows.append({"key": p.key, "priority": p.priority, "root": str(p.root)})
        return CAP.allot(demands, HT._usage(rows, now), R.home(), now).get(key)
    except Exception:  # noqa: BLE001 - the machine cap is extra safety; the project's own caps still hold
        return None


def max_restarts(cfg: dict) -> int:
    return int(cfg.get("limits", {}).get("max_restarts", 3))


def _start_failed(board: B.Board, cfg: dict, tid: str, note: str, what: str) -> int:
    """Put the ticket back with what happened on it; after limits.max_restarts dead or failed starts in a row
    block it for the lead instead of retrying for ever (a too-long tmux socket path fails every time, a
    signed-out login kills every chat). The watcher tells the top chat about the block. Returns the count."""
    board.requeue(tid, note, by="dispatch")
    n = restarts(board.get(tid))[0]
    if n >= max_restarts(cfg):
        board.update(tid, status="blocked", by="dispatch",
                     note=f"{what} ({n} times in a row); fix the cause, then `ak board requeue {tid}`")
    return n


def _merged_since_claim(root: Path, t: dict) -> str:
    """The head a merge of this ticket landed at since its current claim ('' = not merged). A chat that died
    (or a reboot) after its merge must not get the same work started again."""
    from agentrykit import _ccommon as CC
    at = CC.parse_ts((t.get("claim") or {}).get("at") or "")
    for e in reversed(CC.read_events(root)):
        if e.get("kind") == "merged" and t["id"] in (e.get("tickets") or []) and CC.parse_ts(e.get("ts", "")) >= at:
            return str(e.get("head") or "main")
    return ""


def _squashed_branches(root: Path, main: str, limit: int = 2000) -> set[str]:
    """Branches a squash train landed on main. A squash leaves no merge ancestry (the branch is not an
    ancestor of main), only a subject 'Squash <branch> (...)'; read those subjects, newest first."""
    from agentrykit import util
    try:
        r = util.run(["git", "-C", str(root), "log", main, "-n", str(limit), "--format=%s", "--grep=^Squash "])
    except Exception:  # noqa: BLE001 - no git = none, as before
        return set()
    if r.returncode != 0:
        return set()
    return {m.group(1) for line in r.stdout.splitlines() if (m := re.match(r"Squash (\S+)", line))}


@functools.lru_cache(maxsize=4)
def _landed_branches(root: Path, main: str, tip: str, tickets: tuple) -> frozenset:
    """The branches whose work is on main, merged or squashed: one git call each, not two per ticket, and asked again
    only when main moved or other tickets are in review (a watcher asks every minute). `tip`, `tickets`: the key."""
    from agentrykit import util
    r = util.run(["git", "-C", str(root), "for-each-ref", "--merged", main, "--format=%(refname:lstrip=2)", "refs/heads"])
    if r.returncode != 0:
        raise OSError(r.stderr)                 # a failure is not remembered
    return frozenset(set(r.stdout.split()) | _squashed_branches(root, main))


def shipped_reviews(root: Path, cfg: dict, tickets: list[dict]) -> set[str]:
    """The gated roles' review tickets whose work is on main: an `ak merge` landed them, or their branch
    is merged into main. A project that merges outside `ak merge` (squash trains) says so in a 'ships in' note."""
    from agentrykit import _ccommon as CC
    from agentrykit import util
    rev = [t for t in tickets if t.get("status") == "review" and is_gated(cfg, t.get("role", ""))]
    if not rev:
        return set()
    ids = {t["id"] for t in rev}
    out = {i for e in CC.read_events(root) if e.get("kind") == "merged" for i in (e.get("tickets") or []) if i in ids}
    main = str((cfg.get("project") or {}).get("main_branch") or "main")
    try:
        tip = util.run(["git", "-C", str(root), "rev-parse", "-q", "--verify", main]).stdout.strip()
        landed = _landed_branches(root, main, tip, tuple(sorted(ids))) if tip else frozenset()
    except Exception:  # noqa: BLE001 - no git = count them, as before
        landed = frozenset()
    for t in rev:
        if t["id"] in out:
            continue
        br = str(t.get("branch") or CC.ticket_branch(t["id"]))
        if br in landed or CC.ticket_branch(t["id"]) in landed:
            out.add(t["id"])
    return out


def _launch_failed(board: B.Board, cfg: dict, tid: str, err: Exception) -> None:
    _start_failed(board, cfg, tid, f"launch failed: {err}", f"launch failed: {err}")


def execute(root: Path, cfg: dict, state: Path, acts: list[Action], log=print) -> int:
    from agentrykit import launch as L
    board = B.Board(state)
    started = 0
    for a in acts:
        if a.act == "alert":
            from agentrykit import plugin_api as PA
            plugin = a.reason.split(":", 1)[0]
            PA.alert_hourly(root, plugin, "dispatch", a.reason)
            log(f"plugin alert: {a.reason}")
        elif a.act == "requeue":
            cur = board.get(a.ticket)
            if cur.get("status") != "in-progress":
                # the chat finished its work (done, review, parked, blocked) and retired after this pass
                # read the board: it keeps the status the worker gave it, whatever happened to the process
                log(f"skip {a.ticket}: {cur.get('status')}, not in progress; its chat ended after the ticket was set")
                continue
            head = _merged_since_claim(root, cur)
            if head:
                board.update(a.ticket, status="review", by="dispatch",
                             note=f"{a.reason}, but its work is already merged ({head}); not started again")
                log(f"review {a.ticket}: {a.reason}; already merged ({head})")
                continue
            if a.reason.startswith(REBOOT):
                board.requeue(a.ticket, f"{a.reason}; requeued by dispatch", by="dispatch")
                n = reboots(board.get(a.ticket))
                if n >= max_restarts(cfg):
                    board.update(a.ticket, status="blocked", by="dispatch",
                                 note=f"lost in {n} reboots in a row: does this work crash or restart the machine? "
                                      f"Check, then `ak board requeue {a.ticket}`")
                log(f"{'blocked' if n >= max_restarts(cfg) else 'requeued'} {a.ticket}: {a.reason} ({n} reboot(s) in a row)")
                continue
            if a.reason.startswith(RETIRED):
                board.requeue(a.ticket, f"{a.reason}; requeued by dispatch (not a failed start)", by="dispatch")
                log(f"requeued {a.ticket}: {a.reason}")
                continue
            from agentrykit import launch as L
            pane = ((board.get(a.ticket) or {}).get("claim") or {}).get("pane") or ""
            how = (L.last_pane_end(state, pane, a.ticket) or "no exit logged: its pane was killed, or started before the death log"
                   ) if pane.startswith("%") else ""
            n = _start_failed(board, cfg, a.ticket, f"{a.reason}{f' ({how})' if how else ''}; requeued by dispatch",
                              "its chat keeps dying")
            if a.account:
                note_death(state, a.account, _dt.datetime.now().astimezone())
            blocked = n >= max_restarts(cfg)
            log(f"{'blocked' if blocked else 'requeued'} {a.ticket}: {a.reason} ({n} in a row)")
        elif a.act == "preempt":
            p0 = a.reason.split(":", 1)[0].rsplit(" ", 1)[-1]
            try:
                L.retire_pane(cfg, a.pane, f"Pausing {a.ticket} to make room for P0 {p0}; it resumes after",
                              grace=PREEMPT_GRACE)
            except Exception as e:  # noqa: BLE001 - the pane may be gone, or not one the kit started
                log(f"could not pause {a.ticket} for {p0}: {e}")
                continue
            _note_preempt(state, a.ticket, p0)
            with contextlib.suppress(B.BoardError):
                board.update(a.ticket, by="dispatch", note=f"paused for P0 {p0}: asked to checkpoint and close "
                                                            f"(closed after {PREEMPT_GRACE} s); it goes back in "
                                                            "the queue and resumes after")
            from agentrykit import roles as RL, watchdogs as WD
            WD.post(root, cfg, "idlewatch", f"**Paused {a.ticket} to make room for P0 {p0}** (the project is at "
                                            f"its cap). {a.ticket} checkpoints and closes within {PREEMPT_GRACE} s, "
                                            "goes back in the queue and resumes when a slot frees.",
                    [RL.top_role(cfg)])
            log(f"preempt {a.ticket} for P0 {p0}")
        elif a.act == "limited":
            who = a.account or "the Claude login"
            mark_limited(state, a.account, a.reason)
            try:
                if board.get(a.ticket)["status"] == "in-progress":
                    board.requeue(a.ticket, f"{who} hit its usage limit (until {a.reason[:16]}); requeued by dispatch",
                                  by="dispatch")
            except B.BoardError:
                pass
            try:
                L.retire_pane(cfg, a.pane, f"{who} is at its usage limit", grace=5)
            except Exception as e:  # noqa: BLE001 - the pane may be gone, or not one the kit started
                log(f"could not close {a.pane}: {e}")
            log(f"{who}: usage limit until {a.reason[:16]}; requeued {a.ticket}")
        elif a.act == "start":
            try:
                t = board.claim(a.ticket, a.name, account=a.account)
            except B.BoardError as e:
                log(f"skip {a.ticket}: {e}")
                continue
            wt = None
            try:
                if is_gated(cfg, a.role):
                    from agentrykit import worktree as W
                    wt = W.new(root, a.ticket, cfg=cfg)
                packet = write_packet(state, a.ticket, build_packet(root, cfg, t, a.name, worktree=wt))
                pane = L.start_worker(root, cfg, a.role, ticket=a.ticket, account=a.account, model=a.model,
                                      effort=a.effort, name=a.name, packet=packet, cwd=wt)
            except Exception as e:  # anything after the claim requeues the ticket
                _launch_failed(board, cfg, a.ticket, e)
                log(f"launch failed for {a.ticket}: {e}")
                continue
            with board.lock():
                t = board.get(a.ticket)
                t["claim"]["pane"] = pane
                board._write(t)
            started += 1
            log(f"started {a.name} ({a.model}/{a.effort}{', ' + a.account if a.account else ''}) in {pane}")
    _log_file(state, acts)
    return started


PREEMPT_GRACE = 60          # seconds a paused worker gets to checkpoint before its chat is closed
PREEMPT_FILE = "preempt.json"


def _preempting(state: Path, in_progress: set[str], now: _dt.datetime) -> dict[str, str]:
    """Workers asked to close for a P0 that are still in progress, asked within the last 5 min."""
    try:
        d = json.loads((state / PREEMPT_FILE).read_text())
    except (OSError, ValueError):
        return {}
    out = {}
    for w, rec in d.items():
        try:
            fresh = (now - B.parse_time(rec["at"])).total_seconds() < 300
        except (KeyError, TypeError, ValueError):
            continue
        if fresh and w in in_progress:
            out[w] = rec.get("for", "")
    return out


def _note_preempt(state: Path, ticket: str, p0: str) -> None:
    f = state / PREEMPT_FILE
    try:
        d = json.loads(f.read_text())
    except (OSError, ValueError):
        d = {}
    d[ticket] = {"for": p0, "at": B.now()}
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(d))
    os.replace(tmp, f)


def _log_file(state: Path, acts: list[Action]) -> None:
    real = [a for a in acts if a.act not in ("skip", "alert")]
    if not real:
        return
    (state / "logs").mkdir(parents=True, exist_ok=True)
    with open(state / "logs" / "dispatch.log", "a") as fh:
        for a in real:
            fh.write(f"{B.now()} {a.act} {a.ticket} {a.role} {a.name or ''} {a.reason}\n")


def only_waits(root: Path) -> bool:
    """A pass now would start, end and say nothing: every action is a ticket that goes on waiting. The watcher
    asks this itself each minute and starts `ak dispatch` only for real work."""
    state = B.kit_state_dir(root)
    acts = decide(gather(root, B.kit_config(root), state))
    return all(x.act == "skip" and not x.reason.startswith("waits for sign-in ") for x in acts)


def _cmd(a) -> int:
    root = B.project_root()
    state = B.kit_state_dir(root)
    if a.mark_limited:
        mark_limited(state, a.mark_limited, a.until or "")
        print(f"{a.mark_limited}: limited until {a.until}" if a.until else f"{a.mark_limited}: cleared")
        return 0
    if a.signin:
        from agentrykit import signins as SI
        site, _, val = a.signin.partition("=")
        rec = SI.mark(site.strip(), val.strip().lower() not in ("none", "no", "off", "0"), a.hours)
        print(f"sign-in {site.strip()}: " + (f"live until {rec['expires'][11:16]}" if rec["ok"] else "signed out"))
        return 0
    if a.clear_limited:
        mark_limited(state, a.clear_limited, None)
        print(f"{a.clear_limited}: cleared")
        return 0
    cfg = B.kit_config(root)
    with dispatch_lock(state) as got:
        if not got:
            print("another dispatch is running")
            return 0
        if not a.dry_run:                 # a park whose file exists or whose time has passed goes back in the queue
            for tid, why in B.Board(state).wake_parked():
                if not a.json:
                    print(f"woke {tid}: {why}")
        inp = gather(root, cfg, state, a.role)
        acts = decide(inp)
        if a.json:
            print(json.dumps([asdict(x) for x in acts], indent=1))
        if a.dry_run:
            if not a.json:
                for x in acts:
                    print(f"{x.act:8} {x.ticket:7} {x.role:10} {x.name or x.reason}")
            return 0
        execute(root, cfg, state, acts, log=(lambda s: None) if a.json else print)
        _signin_alert(root, cfg, acts, inp.history)
    return 0


def _signin_alert(root: Path, cfg: dict, acts: list[Action], tickets: list[dict]) -> None:
    """Tickets held for a dead sign-in: the owner gets one Slack DM per site and expiry."""
    held = [(x.ticket, x.reason.split(":", 1)[0].removeprefix("waits for sign-in ")) for x in acts
            if x.act == "skip" and x.reason.startswith("waits for sign-in ")]
    if not held:
        return
    from agentrykit import signins as SI
    try:
        board = {t["id"]: t for t in tickets}
        did = SI.alert_held(cfg.get("project", {}).get("name") or root.name,
                            [(tid, (board.get(tid) or {}).get("priority") or "P1", site) for tid, site in held])
    except Exception as e:  # noqa: BLE001 - an alert must never stop dispatch
        did = [f"sign-in alert failed: {type(e).__name__}: {e}"]
    for line in did:
        print(line)


def register(sub) -> None:
    p = sub.add_parser("dispatch", help="start worker chats for queued tickets, up to the caps")
    p.add_argument("--role", help="only this role")
    p.add_argument("--dry-run", action="store_true", help="print the decision, start nothing")
    p.add_argument("--json", action="store_true")
    p.add_argument("--mark-limited", metavar="CONFIG_DIR",
                   help="start no chat on this Claude config dir until --until")
    p.add_argument("--until", metavar="ISO_TIME")
    p.add_argument("--clear-limited", metavar="CONFIG_DIR", help="chats may start on it again")
    p.add_argument("--signin", metavar="SITE[=none]",
                   help="record a web sign-in live now (e.g. hub; lasts 8 h or --hours), or SITE=none: signed out. "
                        "--wait-browser tickets of a project listing it in dispatch.browser_signins wait while it is "
                        "not live (aws-sso is read from ~/.aws/sso/cache)")
    p.add_argument("--hours", type=float, help="with --signin: how long the sign-in lasts (default 8)")
    p.set_defaults(func=_cmd)
