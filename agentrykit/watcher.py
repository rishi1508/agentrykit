"""`ak watch`: the one background process per project. Each tick it reads the board,
new lines of events.jsonl, the slots, free memory and spend, runs one `ak dispatch`, and wakes
the top chat (roles.top_role: the assistant, else the lead) only when something needs a decision.
In a team the assistant forwards to the lead. `lead.*` keys configure the top chat, whatever its role.

Actionable (goes to the top chat):
  - a ticket moved to blocked (with its last note) or to review
  - an in-progress ticket with no board update for watch.stalled_minutes
  - the gate red watch.gate_fail_streak (2) times in a row; a merge conflict; a slot timeout
  - a slot held past limits.<kind>_max_hold_min (a gate only while it is not working: no fresh log, its process
    tree using no CPU between ticks), or work queued for a slot over 30 min
  - no merge for watch.no_merge_hours while tickets wait in review
  - free memory under limits.mem_floor_gb / 2 (urgent: skips the digest window and quiet hours)
  - today's estimated spend past budget.pace_target_pct of budget.daily_usd_max, and the cap itself (once a day each)
  - the daily $/merge line (once a day, outside quiet hours)
  - main acted on this board (`ak projects act`: a `direct_action` event), one line per action
  - with channel.enabled: a new channel post that @mentions a role or @all (urgent when posted --urgent); with a
    separate lead, one to @lead / @Manager goes to the lead's own pane instead (own digest window)
Never: claims, starts, notes, merges on their own; the one exception: an `ak merge` that died without a
result (merge.reap_dead_merges) gets a ticket note and is started again, as the same chat role. Non-urgent items wait and go out together at
most once per lead.digest_minutes, at most 10 lines, and in schedule.quiet_hours only
what is for the owner (the daily $/merge line; all of it with lead.notify = "command") waits, unless urgent. A review
or blocked notice on a P0 ticket is urgent.
Delivery (lead.notify): "auto" (default) types into the cockpit's top pane (window named after the top
role) when a top chat runs, else appends to <state>/watch/outbox.md; "tmux" uses lead.tmux_target; "command" runs
lead.command with {line}. Every message is also kept in <state>/logs/watch.log.

State: <state>/watch/{pid, state.json, outbox.md}. `ak watch run` holds an flock on the pid file,
so a second copy exits at once; `start`/`stop` act on that pid, never by pattern. Nothing is ever
re-armed: one loop, started by `ak up` (or `ak watch unit` for a systemd user service).
"""
from __future__ import annotations

import datetime as _dt
import fcntl
import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

import signal

from agentrykit._ccommon import (cfg_get, iso, load_config, log_event, mem_available_gb, now, parse_ts,
                                 read_events, repo_root, state_dir)
from agentrykit import util as _util
from agentrykit.sleepclock import awake

PREFIX = "[ak]"
QUEUE_WAIT_ALERT_SEC = 30 * 60
MAX_LINES = 10
STALE_NOTICE_S = 12 * 3600      # a waiting notice older than this is dropped, not typed
GROUP_CHARS = 60                # notices from one sender that agree on this many leading chars are one line

# event kinds: today's names and the older ones merge.py/slots.py write
_KIND = {"merge": "merged", "merged": "merged", "gate_failed": "gate_failed",
         "conflict": "conflict", "slot_timeout": "slot_timeout"}


def _kind(ev: dict) -> str:
    k = str(ev.get("kind", ""))
    if k == "gate.end":
        return "" if ev.get("ok") else "gate_failed"
    return _KIND.get(k, "")


def _ts(ev: dict) -> str:
    return str(ev.get("ts") or ev.get("at") or "")


def _num(cfg: dict, keys: tuple[str, ...], default: float) -> float:
    for k in keys:
        v = cfg_get(cfg, k, None)
        if v not in (None, ""):
            try:
                return float(v)
            except (TypeError, ValueError):
                pass
    return float(default)


def _ago(d: _dt.timedelta) -> str:
    m = int(d.total_seconds() // 60)
    return f"{m // 60}h" if m >= 120 else f"{m}m"


# ---------------------------------------------------------------- paths

def watch_dir(root: Path) -> Path:
    d = state_dir(root) / "watch"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _log_path(root: Path) -> Path:
    d = state_dir(root) / "logs"
    d.mkdir(parents=True, exist_ok=True)
    return d / "watch.log"


# ---------------------------------------------------------------- sources

def board_tickets(root: Path) -> list[dict] | None:
    try:
        from agentrykit.board import board_for  # type: ignore
        ts = board_for(root).all()
    except Exception:
        return None
    if any(t.get("role") == "lead" and t.get("status") not in ("done", "cancelled") for t in ts):
        try:   # a solo setup's open lead tickets move to the assistant on the first board load after migration
            from agentrykit import roles as R
            if any(x.startswith("tickets:") for x in R.migrate_top_role(root)):
                ts = board_for(root).all()
        except Exception:
            pass
    return ts


def slot_status(root: Path, cfg: dict) -> dict:
    try:
        from agentrykit import slots
        return slots.status(root, cfg)
    except Exception:
        return {}


def _silent_since(root: Path, at: _dt.datetime, tickets: list[dict], slots_st: dict | None) -> dict[str, _dt.datetime]:
    """When each ticket went quiet: its last board update, or later the last time its own `ak merge` (gate label
    "merge T-n") or a train with it ("train T-a T-b") held or waited for the gate slot (a worker waiting on
    its gate is not silent; the clock restarts when the merge ends). Gate sightings are kept in watch/gated.json."""
    f = watch_dir(root) / "gated.json"
    ts = at.timestamp()
    gated = {k: v for k, v in _load_state(f).items() if isinstance(v, (int, float)) and ts - v < 86400}
    g = (slots_st or {}).get("gate") or {}
    for e in list(g.get("holders") or []) + list(g.get("waiting") or []):
        w = str(e.get("label", "")).split()
        if w[:1] in (["merge"], ["train"]):
            gated.update((tid, ts) for tid in w[1:])
    _save_state(f, gated)
    from agentrykit import board as _B
    tkey = _B.key_of(root)
    out = {}
    for t in tickets:
        last = max(gated.get(t["id"], 0), gated.get(_B.shown(t["id"], tkey), 0))
        upd = parse_ts(str(t.get("updated", "")))
        out[t["id"]] = max(upd, _dt.datetime.fromtimestamp(last, upd.tzinfo)) if last else upd
    return out


def _quiet_for(since: _dt.datetime, at: _dt.datetime) -> _dt.timedelta:
    """How long since `since`, without the time the machine slept (lid closed)."""
    return _dt.timedelta(seconds=awake(since.timestamp(), at.timestamp()))


def _last_note(t: dict) -> str:
    for n in reversed(t.get("notes") or []):
        text = str(n.get("text", ""))
        if not text.startswith(("status ", "claimed by", "added (")):
            return text
    return ""


def _short(s: str, n: int = 90) -> str:
    s = " ".join(s.split())
    return s if len(s) <= n else s[: n - 1] + "…"


# ---------------------------------------------------------------- one tick

def tick(root: Path, cfg: dict, st: dict, *, at: _dt.datetime | None = None,
         tickets: list[dict] | None = None, slots_st: dict | None = None,
         mem_gb: float | None = -1.0, spend_usd: float | None = None, daily_line: str | None = None
         ) -> list[tuple[str, str, bool]]:
    """Find new actionable items. Returns [(dedupe key, text, urgent, to)]; `to` is "top" (the top chat) or "lead"
    (the lead's own chat). Updates `st` in place. Inputs default to live reads; tests pass them in."""
    at = at or now()
    items: list[tuple[str, str, bool, str]] = []
    seen: dict = st.setdefault("seen", {})

    def add(key: str, text: str, urgent: bool = False, to: str = "top") -> None:
        if key not in seen:
            seen[key] = iso(at)
            items.append((key, text, urgent, to))

    # board transitions
    tickets = board_tickets(root) if tickets is None else tickets
    slots_st = slot_status(root, cfg) if slots_st is None else slots_st
    if tickets is not None:
        prev: dict = st.get("board")
        cur = {t["id"]: t.get("status", "") for t in tickets}
        stuck_min = _num(cfg, ("watch.stalled_minutes",), _num(cfg, ("watcher.stuck_ticket_hours",), 3) * 60)
        from agentrykit import board as _B
        tkey = _B.key_of(root)
        quiet = _silent_since(root, at, tickets, slots_st)
        from agentrykit import loginguard as LG
        stuck_min = 0 if stuck_min and LG.quiet(cfg, at.timestamp()) else stuck_min   # no login answers
        for t in tickets:
            tid, s = t["id"], t.get("status", "")
            sid = _B.shown(tid, tkey)                 # what people read: ACME-12
            if prev is not None and prev.get(tid) != s:
                p0 = t.get("priority") == "P0"       # a P0 waiting on a decision is urgent
                if s == "blocked":
                    add(f"blocked:{tid}:{t.get('updated', '')}", f"{sid} blocked: {_short(_last_note(t))} → ak board show {sid}",
                        urgent=p0)
                elif s == "review":
                    add(f"review:{tid}:{t.get('updated', '')}", f"{sid} ready for review", urgent=p0)
                w = t.get("woke") or {}
                if w and prev.get(tid) == "parked":                     # what a parked ticket waited for is over
                    add(f"woke:{tid}:{w['at']}", f"{sid} is no longer parked: {_short(w['why'])} → {_short(t.get('title', ''), 60)}")
            if s == "in-progress" and stuck_min:
                gap = _quiet_for(quiet[tid], at)
                if gap.total_seconds() > stuck_min * 60:
                    add(f"stuck:{tid}:{t.get('updated', '')}",
                        f"{sid} silent {_ago(gap)} → ak board show {sid}")
        st["board"] = cur
        review = sorted(tid for tid, s in cur.items() if s == "review")
    else:
        review = []

    # gate and merge events since last tick
    # (by position: the file only grows, and several events can share one second)
    allev = read_events(root)
    done = st.get("events_n")
    if done is None or done > len(allev):  # first run, or the file was rotated
        merged = [_ts(e) for e in allev if _kind(e) == "merged"]
        if merged:
            st["last_merge"] = merged[-1]
        done = len(allev)
    evs = allev[done:]
    st["events_n"] = len(allev)
    streak = int(st.get("gate_streak", 0))
    need = int(_num(cfg, ("watch.gate_fail_streak", "watcher.gate_fail_streak"), 2) or 2)
    for ev in evs:
        k, ts = _kind(ev), _ts(ev)
        if k == "merged":
            streak = 0
            st["last_merge"] = ts
        elif k == "gate_failed":
            streak += 1
            if streak >= need:
                who = ", ".join(ev.get("tickets") or []) or "?"
                add(f"gatered:{ts}", f"gate red {streak}x in a row (last: {who}) → ak merge --log")
        elif k == "conflict":
            add(f"conflict:{ev.get('ticket')}:{ts}", f"{ev.get('ticket')} conflicts with main → rebase in its worktree")
        elif k == "slot_timeout":
            add(f"slottimeout:{ts}", f"{ev.get('slot_kind')} slot timed out: {_short(str(ev.get('label', '')), 50)}")
        elif ev.get("kind") == "direct_action":  # main acted on this board (`ak projects act`)
            tid = ev.get("ticket") or "?"
            add(f"direct:{tid}:{ev.get('verb')}:{ts}:{len(seen)}",
                f"{ev.get('by') or 'main'} did: board {_short(str(ev.get('args', '')), 100)} → ak board show {tid}")
        elif ev.get("kind") == "watch.alert":  # from a plugin (ctx.alert) or a misbehaving plugin hook
            who = f"plugin {ev['plugin']}: " if ev.get("plugin") else ""
            add(f"alert:{ev.get('plugin', '')}:{ev.get('what', '')}:{ts}",
                f"{who}{ev.get('what', '')}{' - ' + _short(str(ev.get('detail')), 120) if ev.get('detail') else ''}")
    st["gate_streak"] = streak

    # slots
    gate_cpu: dict = st.get("gate_cpu") or {}
    for kind, s in (slots_st or {}).items():
        hold_min = float(cfg_get(cfg, f"limits.{kind}_max_hold_min", 0) or 0)
        for h in s.get("holders", []):
            if hold_min and h.get("held_sec", 0) > hold_min * 60 + 120:
                if kind == "gate":  # a gate is judged by its work, not slot age
                    from agentrykit.watchdogs import gate_holder_busy
                    quiet_s = float(cfg_get(cfg, "watchdogs.idle_hold_min", 45) or 45) * 60
                    if gate_holder_busy(root, h, quiet_s=quiet_s, cpu=gate_cpu):
                        continue
                add(f"slotheld:{kind}:{h.get('pid')}:{h.get('since')}",
                    f"{kind} slot stuck {h['held_sec'] // 60}m (pid {h.get('pid')})")
        long_wait = [w for w in s.get("waiting", []) if w.get("waited_sec", 0) > QUEUE_WAIT_ALERT_SEC]
        if long_wait:
            add(f"queue:{kind}:{at:%Y%m%d%H}", f"{len(long_wait)} waiting >30m for the {kind} slot")
    held = {str(h.get("pid")) for h in ((slots_st or {}).get("gate") or {}).get("holders", [])}
    st["gate_cpu"] = {p: n for p, n in gate_cpu.items() if p in held}

    # no merge for a while, with work waiting
    nm_h = _num(cfg, ("watch.no_merge_hours", "watcher.no_merge_hours"), 6)
    if nm_h and review:
        last = parse_ts(st.get("last_merge", "")) if st.get("last_merge") else None
        st.setdefault("watch_started", iso(at))
        ref = last or parse_ts(st["watch_started"])
        if _quiet_for(ref, at).total_seconds() > nm_h * 3600:
            add(f"nomerge:{ref.isoformat()}", f"no merge for {nm_h:g}h; {len(review)} in review ({', '.join(review[:4])})")

    # memory
    if mem_gb == -1.0:
        mem_gb = mem_available_gb()
    floor = float(cfg_get(cfg, "limits.mem_floor_gb", 0) or 0)
    if floor and mem_gb is not None:
        if mem_gb < floor / 2:
            add(f"mem:{at:%Y%m%d%H}", f"free memory {mem_gb:.1f} GB < floor {floor:g} GB; hold new chats", urgent=True)

    # budget + daily line (once a day each)
    today = at.astimezone().strftime("%Y-%m-%d")
    from agentrykit.budget import daily_cap
    cap = daily_cap(cfg)
    if cap and spend_usd is not None:
        pct = float(cfg_get(cfg, "budget.pace_target_pct", 80) or 80)
        if spend_usd >= cap:
            add(f"budgetstop:{today}", f"daily $ cap reached: ${spend_usd:.2f} of ${cap:g}; no new chats until "
                                      f"midnight (budget.daily_usd_max)", urgent=True)
        elif spend_usd >= cap * pct / 100:
            add(f"budget:{today}", f"spend ${spend_usd:.2f} today is past {pct:g}% of ${cap:g}")
    if daily_line:
        add(f"daily:{today}", daily_line)

    # channel: a new post that @mentions a role (or @all) wakes the top chat; urgent ones skip the digest window
    if cfg_get(cfg, "channel.enabled", False):
        from agentrykit import channel as CH
        posts, st["channel_off"] = CH.since(root, st.get("channel_off"))
        for e in posts:
            names = CH.woken(cfg, e)
            text = (f"channel {' '.join('@' + n for n in names)} from {e.get('from') or '?'}: "
                    f"{_short(e.get('body') or '', 120)} → ak channel read")
            for to in CH.wakes(cfg, names):     # @lead / @Manager wakes the lead's own chat
                add(f"chan:{e.get('id')}" + (":lead" if to == "lead" else ""), text, urgent=bool(e.get("urgent")),
                    to=to)

    # keep the dedupe map small
    cutoff = at - _dt.timedelta(days=3)
    st["seen"] = {k: v for k, v in seen.items() if parse_ts(v) >= cutoff}
    return items


def compose(items: list[str]) -> str:
    return f"{PREFIX} " + "; ".join(items)


_CHAN = re.compile(r"^channel (?:@\S+ )+from (?P<who>[^:]+): (?P<body>.*)$")
_LABEL = re.compile(r"^\W*(?P<label>[A-Z][A-Z0-9 _-]{3,}?)\s*:")


def notice_group(text: str) -> str:
    """What makes two notices "the same news": a watchdog's label (DISK GUARD, whatever its value or status) from the
    same sender, 'no merge for' alerts, else the first GROUP_CHARS chars. The newest of a group supersedes the rest."""
    first = text.split("\n", 1)[0].lstrip("- ").strip()
    m = _CHAN.match(first)
    if m:
        lab = _LABEL.match(m.group("body"))
        if lab:
            return f"{m.group('who')}|{lab.group('label')}"
    if first.startswith("no merge for "):
        return "no merge for"
    return first[:GROUP_CHARS]


def squash(pending: list[dict], at: _dt.datetime, max_age_s: float = STALE_NOTICE_S) -> list[dict]:
    """Waiting notices -> what is worth typing: drop those older than `max_age_s`, and collapse a group (same
    sender and label, or same first GROUP_CHARS chars) into its newest entry with "n" = how many it stands for.
    Entries with no "at" are stamped `at` (kept; their age starts now). Order: by the newest entry of each group."""
    groups: dict[str, dict] = {}
    for p in pending:
        p.setdefault("at", iso(at))
        if (at - parse_ts(p["at"])).total_seconds() > max_age_s:
            continue
        g = notice_group(p["text"])
        old = groups.pop(g, None)       # re-insert last: dict order = newest group last
        n = int(p.get("n", 1)) + (int(old.get("n", 1)) if old else 0)
        groups[g] = {**p, "n": n, "urgent": bool(p.get("urgent")) or bool(old and old.get("urgent"))}
    return list(groups.values())


_NOTICE_STATUS = {"blocked": "blocked", "review": "review", "stuck": "in-progress"}


def _ticket_of(key: str) -> dict:
    """A board notice's ticket and the status it reported, from its dedupe key ("review:T-7:<updated>")."""
    kind, _, rest = key.partition(":")
    if kind not in _NOTICE_STATUS or not rest:
        return {}
    return {"tid": rest.split(":", 1)[0], "status": _NOTICE_STATUS[kind]}


def settled_dropped(pending: list[dict], board: dict | None) -> list[dict]:
    """Waiting notices minus the board ones whose ticket has since left the status they reported ('silent'
    and 'ready for review' typed hours after the ticket was done). A ticket gone from the board counts as moved on.
    No board read (None): kept as they are."""
    if board is None:
        return list(pending)
    return [p for p in pending if not p.get("tid") or board.get(p["tid"]) == p.get("status")]


def clear(root: Path) -> int:
    """`ak watch clear`: forget every waiting notice and every message the top chat's pane could not take
    (already read or answered elsewhere). Returns how many were dropped."""
    from agentrykit._ccommon import file_lock
    sp = watch_dir(root) / "state.json"
    st = _load_state(sp)
    n = len(st.get("pending") or [])
    if n:
        st["pending"] = []
        _save_state(sp, st)
    q = _queue_path(root)
    with file_lock(q.with_suffix(".lock")):
        if q.exists():
            n += len(_load_state(q).get("texts", []))
            q.unlink(missing_ok=True)
    return n


def render(p: dict) -> str:
    n = int(p.get("n", 1))
    return p["text"] if n <= 1 else f"{p['text']} (x{n}, latest shown)"


def compose(items: list[str]) -> str:
    """One message: a single line when there is one item, else a header and up to MAX_LINES lines."""
    if len(items) == 1:
        return f"{PREFIX} {items[0]}"
    shown = items[:MAX_LINES]
    more = len(items) - len(shown)
    body = "\n".join(f"- {i}" for i in shown) + (f"\n- …and {more} more (ak watch status)" if more else "")
    return f"{PREFIX} {len(items)} things need you:\n{body}"


def in_quiet_hours(cfg: dict, at: _dt.datetime) -> bool:
    spec = str(cfg_get(cfg, "schedule.quiet_hours", "") or "").strip()
    if not spec or "-" not in spec:
        return False
    try:
        from zoneinfo import ZoneInfo
        local = at.astimezone(ZoneInfo(str(cfg_get(cfg, "schedule.timezone", "UTC") or "UTC")))
    except Exception:
        local = at.astimezone()
    try:
        a, b = (_dt.time.fromisoformat(x.strip()) for x in spec.split("-", 1))
    except ValueError:
        return False
    t = local.time().replace(second=0, microsecond=0)
    return (a <= t < b) if a <= b else (t >= a or t < b)


# ---------------------------------------------------------------- delivery

def lead_pane(cfg: dict) -> str | None:
    """The cockpit's top pane (in the home tab; older cockpits named the window after the top role), when a top
    chat runs there."""
    if (cfg_get(cfg, "lead.mode", "chat") or "chat") == "none":
        return None
    try:
        from agentrykit import launch as L
        from agentrykit import roles as R
        sess, top = L.session_name(cfg), R.top_role(cfg)
    except Exception:
        return None
    # Never ask tmux for "=sess:top.0": when that window is gone tmux 3.4 answers with the current pane, and
    # the message (or /exit) lands in the board pane. List the session's panes and match the window name here.
    ok = subprocess.run(["tmux", "-u", "list-panes", "-s", "-t", f"={sess}", "-F", _LEAD_FMT], capture_output=True, text=True)
    if ok.returncode != 0:
        return None
    for line in ok.stdout.splitlines():
        f = line.split(L.SEP)
        if len(f) == 4 and f[0] in ("home", top) and f[2] != "1" and "agentrykit launch" in f[3]:
            return f[1]                     # the chat itself, not the board pane split beside it
    return None


_LEAD_FMT = "|;|".join(["#{window_name}", "#{pane_id}", "#{pane_dead}", "#{pane_start_command}"])
_SGR = re.compile(r"\x1b\[[0-9;:]*m")
_SGR_SPLIT = re.compile(r"(\x1b\[[0-9;:]*m)")
_RULE = re.compile(r"^[╭╰]?(?:[─━]* ?[^─━\s][^─━]{0,79} )?[─━]{8,}(?: [^─━]{1,80} ?[─━]*)?[╮╯]?$")  # may carry a label: "──── Acme Lead ─"
# Claude Code titles its input box with the chat's title + "(Branch)", as wide as the pane (165 columns seen);
# a title over 80 characters hid the box and every message queued. Taken as a border only right above the prompt.
# a long title on a narrower pane leaves fewer dashes before it (7 seen on 109 columns), so any number will do.
# a title wider than the pane is cut with "…" and leaves no dashes before it, only " ─" after (%9, 55 columns).
_TITLED = re.compile(r"^(?:[─━]+ [^─━]{1,300} ?[─━]*|[^─━]{1,300} [─━]+)$")
_SCROLLED = re.compile(r"↑ \d+ more")                            # a tall input box shows only its end
_MENU = re.compile(r"❯ \d+\. ")
_SPINNER = re.compile(r"… \((?:\d+[hms] ?)+ ·")                  # "✶ Working… (2m 16s · ↓ 9.7k tokens)"


def _typed_cells(line: str) -> str:
    """A `capture-pane -e` line without its styles and without the cells that are not typed text: dim ones (ESC[2m,
    a placeholder or suggestion: ghost text) and reverse ones (ESC[7m, the drawn cursor block). tmux 3.4 merges
    attributes into one sequence (ESC[2;7m, ESC[0;2m), so each sequence's parameters are read in turn."""
    out, dim, rev = [], False, False
    for part in _SGR_SPLIT.split(line):
        if not part.startswith("\x1b["):
            if not dim and not rev:
                out.append(part)
            continue
        ps = part[2:-1].split(";")
        i = 0
        while i < len(ps):
            p = ps[i]
            if p in ("", "0"):
                dim = rev = False
            elif p == "2":
                dim = True
            elif p == "22":
                dim = False
            elif p == "7":
                rev = True
            elif p == "27":
                rev = False
            elif p in ("38", "48", "58"):           # a colour: 38;5;N or 38;2;R;G;B, not attributes
                i += 2 if i + 1 < len(ps) and ps[i + 1] == "5" else 4
            i += 1
    return "".join(out)


def _live_box(plain: list[str]) -> bool:
    """The last box on this screen (lines without styles) is an input line, not a dialog: "❯ text" between two rules."""
    rules = [i for i, x in enumerate(plain) if _RULE.match(x) or _TITLED.match(x)]
    return any(i + 1 < len(plain) and plain[i + 1].startswith(("❯", ">")) and not _MENU.match(plain[i + 1])
               for i in rules[-2:])


def read_screen(screen: str) -> dict:
    """What a chat's screen (`capture-pane -e`) shows. "draft": the unsent text on its input line ("" = empty,
    None = no input line on screen, e.g. a dialog or not a chat; "…" first: the box shows only its end; "…" last: the
    pane ends before the box does); "busy": a turn is running."""
    if pending_prompt(screen):      # a dialog drawn between two rules read as a draft
        return {"draft": None, "busy": False}
    lines = screen.rstrip("\n").split("\n")
    plain = [_SGR.sub("", x).strip() for x in lines]
    # a scrolled box's first shown line is wrapped text, not the prompt ("↑ 5 more  <title…> ─", 55x23)
    rules = [i for i, x in enumerate(plain) if _RULE.match(x)
             or (_TITLED.match(x) and (_SCROLLED.search(x)
                                       or i + 1 < len(plain) and plain[i + 1].replace("\xa0", " ").startswith(("❯", ">"))))]
    # a document panel above the box leaves it no room: its lower rule is off the pane and the last rule is its
    # upper one. Read as a box of its own, the gap above it looked empty, and each pass pasted a message on top.
    # Its rows are the prompt and indented text; a menu's "❯ 1. Yes" there is a dialog, never an input line.
    last = rules[-1] if rules else len(lines)
    under = [_SGR.sub("", x).replace("\xa0", " ") for x in lines[last + 1:]]
    cut = bool(under) and (bool(_SCROLLED.search(plain[last])) or under[0].startswith("❯")) \
        and all(not x.strip() or x.startswith("  ") for x in under[1:])
    if cut and _MENU.match(under[0]):
        return {"draft": None, "busy": False}
    if len(rules) < 2 and not cut:
        return {"draft": None, "busy": False}
    a, b = (last, len(lines)) if cut else (rules[-2], rules[-1])
    typed = []
    for x in lines[a + 1:b]:
        x = _typed_cells(x).replace("\xa0", " ").strip().strip("│").strip()
        typed.append(x if typed else re.sub(r"^[>❯]\s*", "", x))   # the prompt is on the first line only
    busy = any("esc to in" in x for x in plain[b + 1:]) or any(_SPINNER.search(x) for x in plain[max(0, a - 6):a])
    draft = " ".join(t for t in typed if t)
    if draft and _SCROLLED.search(plain[a]):
        draft = "\u2026" + draft
    if draft and cut:
        draft += "\u2026"
    return {"draft": draft, "busy": busy}


QUESTION_OPEN = "a question is open on its screen"      # nothing is typed or pressed there
OWNER_QUIET_S = 20         # watch.owner_quiet_s: no key from a client looking at the pane for this long
QUIET_GAP_S = 3.0          # AGENTRYKIT_QUIET_GAP: the input line must be empty on two looks this far apart
                           # (cfg watch.quiet_gap_s, set only by Home's own cfg; the env var still wins)


def _pause(name: str, default: float) -> float:
    try:
        return max(0.0, float(os.environ.get(name, default)))
    except ValueError:
        return default


def _owner_quiet_s(cfg: dict | None) -> float:
    return _num(cfg or {}, ("watch.owner_quiet_s",), OWNER_QUIET_S)


def _look(pane: str, closing: bool, ours: str = "") -> tuple[str, str]:
    """One look at a chat pane: (why not, its pane id). See send_problem."""
    r = subprocess.run(["tmux", "-u", "display-message", "-p", "-t", pane, "#{pane_in_mode} #{pane_id}"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        return "the pane is gone", ""
    f = (r.stdout or "").split()
    if f and f[0] == "1":
        return "the pane is in copy-mode (scrolled back)", ""
    pid = f[1] if len(f) > 1 else pane
    screen = _capture(pane)
    if pending_prompt(screen):
        return QUESTION_OPEN, pid
    seen = read_screen(screen)
    if seen["draft"] and not _same(seen["draft"], ours):
        return "an unsent draft is on its input line", pid
    if seen["draft"] is None:
        return "no empty input line on screen", pid
    if closing and seen["busy"]:
        return "the chat is mid-turn", pid
    return "", pid


def _capture(pane: str) -> str:
    c = subprocess.run(["tmux", "-u", "capture-pane", "-p", "-e", "-t", pane], capture_output=True, text=True)
    return (c.stdout or "") if c.returncode == 0 else ""


def owner_active(pane_id: str, quiet_s: float, clock=time.time) -> str:
    """Why not ("" = quiet): an attached tmux client whose active pane is `pane_id` had a key (or click) less than
    `quiet_s` ago, so the owner may be typing there. tmux keeps client_activity per client, not per pane."""
    if quiet_s <= 0:
        return ""
    r = subprocess.run(["tmux", "-u", "list-clients", "-F", "#{client_activity}|#{pane_id}"], capture_output=True, text=True)
    if r.returncode != 0:
        return ""
    for line in (r.stdout or "").splitlines():
        act, _, pid = line.partition("|")
        try:
            ago = clock() - int(act)
        except ValueError:
            continue
        if pid.strip() == pane_id and ago < quiet_s:
            return f"the owner used this pane {max(0, int(ago))} s ago (waits for {int(quiet_s)} s of quiet)"
    return ""


def send_problem(pane: str, *, closing: bool = False, cfg: dict | None = None, owner_asked: bool = False,
                 sleep=time.sleep, ours: str = "") -> str:
    """Why nothing may be typed into `pane` right now ("" = go ahead). The input line must be empty on two looks
    AGENTRYKIT_QUIET_GAP (3 s) apart: typing would be appended to an unsent draft, and in copy-mode the keys never
    reach the chat. Then no attached client looking at the pane may have had a key for watch.owner_quiet_s
    (else an owner typing between our look and our Enter gets half a text sent). `owner_asked` (a menu
    action the owner just chose) skips that last check. `closing` (for /exit) also wants no running turn. `ours`:
    exactly this text on the input line counts as empty (our own message, pasted but its Enter lost)."""
    why, pid = _look(pane, closing, ours)
    if why:
        return why
    gap = _pause("AGENTRYKIT_QUIET_GAP", _num(cfg or {}, ("watch.quiet_gap_s",), QUIET_GAP_S))
    if gap:
        sleep(gap)
    why, pid = _look(pane, closing, ours)
    if why:
        return why
    return "" if owner_asked else owner_active(pid, _owner_quiet_s(cfg))


def type_message(target: str, text: str, *, cfg: dict | None = None, owner_asked: bool = False,
                 closing: bool = False, sleep=time.sleep, pending: bool = False) -> str:
    """THE way the kit types into a chat (every typer goes through here): check the pane is quiet, type, check
    the input line holds exactly our text, then Enter. Returns "" when sent, else why not (nothing was submitted,
    and the owner's own text is never sent or changed); LEFT: our text waits on the input line, its Enter not
    taken. `pending`: this message got LEFT before; an empty input line now means it was sent by hand."""
    # one paste, then Enter: a multi-line message must not submit line by line, and a carriage return or any
    # other control character in it must not act as a key press
    # (term.safe_text: escape sequences and C0/C1 controls go, an 8-bit CSI too)
    from agentrykit.term import safe_text
    line = safe_text(re.sub(r"\r\n|\r|\n", " | ", text).replace("\t", " "), lines=False)
    draft = read_screen(_capture(target))["draft"]
    if pending and draft == "":
        return ""                       # the owner pressed Enter on it by hand: never typed a second time
    # a long message is folded into one or more "[Pasted text #n]" chips, which never equal our text: when
    # this message was pasted before (pending), a line of nothing but chips is ours: Enter only, never a 2nd paste
    held = pending and (_chips(draft) or _part_folded(draft, line))
    why = send_problem(target, closing=closing, cfg=cfg, owner_asked=owner_asked, sleep=sleep,
                       ours=draft if held else line)
    if why:
        return why
    return _type_line(target, line, cfg=cfg, owner_asked=owner_asked, sleep=sleep, held=held)


def _send_tmux(target: str, text: str, cfg: dict | None = None, owner_asked: bool = False) -> bool:
    """Type one message and submit it. False when it was not sent (see type_message)."""
    return not type_message(target, text, cfg=cfg, owner_asked=owner_asked)


def _flat(s: str) -> str:
    return re.sub(r"\s", "", s or "")


_PASTED = re.compile(r"^(?:\[Pasted text #\d+[^\]]*\]\s*)+$")   # Claude Code folds a long paste into one or more
                                                               # of these (a 3 KB message came as two)


def _chips(draft: str | None) -> bool:
    """The input line holds nothing but folded-paste chips."""
    return bool(draft) and bool(_PASTED.match(draft.strip()))


LEFT = "not sent yet: the message is on the input line but its Enter was not taken"
SEND_ENTERS = 4             # Enter presses at most, while our text still sits on the input line


def _same(draft: str | None, line: str) -> bool:
    """The input line holds exactly `line`; a scrolled box ("…" first, see read_screen) shows the end of it."""
    if draft is None or not line:
        return False
    if draft.endswith("\u2026") and _flat(draft) != _flat(line):        # the box's end is off the pane
        part, whole = _flat(draft.strip("\u2026")), _flat(line)
        return len(part) >= min(CHIP_TEXT_MIN, len(whole)) and (part in whole if draft.startswith("\u2026") else whole.startswith(part))
    if draft.startswith("\u2026"):
        end = _flat(draft[1:])
        return bool(end) and _flat(line).endswith(end)
    return _flat(draft) == _flat(line)


_CHIP = re.compile(r"\[Pasted text #\d+[^\]]*\]")
CHIP_TEXT_MIN = 12          # so little text beside a chip could be a person's own


def _part_folded(draft: str | None, line: str) -> bool:
    """Claude Code may fold only a part of a long paste: "[Pasted text #154]rest of our text". Ours when the
    text around the chips is `line` with holes: its start before the first chip, its end after the last one, and
    whatever stands between two chips in that order. A scrolled box ("…" first) shows no start."""
    if not draft or not line:
        return False
    scrolled = draft.startswith("\u2026")
    parts = [_flat(p) for p in _CHIP.split(draft.lstrip("\u2026"))]
    full = _flat(line)
    if len(parts) < 2 or sum(map(len, parts)) < CHIP_TEXT_MIN or not full.endswith(parts[-1]):
        return False
    if not scrolled and not full.startswith(parts[0]):
        return False
    at, end = 0, len(full) - len(parts[-1])
    for p in parts[:-1]:
        i = full.find(p, at, end)
        if i < 0:
            return False
        at = i + len(p)
    return True


def _is_ours(draft: str | None, line: str) -> bool:
    return _same(draft, line) or _chips(draft) or _part_folded(draft, line)


def _type_line(target: str, line: str, *, cfg: dict | None = None, owner_asked: bool = False,
               sleep=time.sleep, held: bool = False) -> str:
    """Type `line`, then press Enter SEPARATELY (text and Enter in one burst is read as a paste by Claude Code, so
    the Enter lands inside it), and only when the input line then holds exactly `line` and nobody touched the pane:
    the owner may have started typing after the quiet check. Otherwise our characters come back out (only when
    the draft ends with them) and nothing is submitted. Exactly `line` already on the input line (pasted before, its
    Enter lost) is not pasted again: Enter only. After Enter, while our text still sits there, Enter again
    (SEND_ENTERS in all); still there after that, or the owner busy meanwhile: LEFT, for a later Enter-only try."""
    pid = subprocess.run(["tmux", "-u", "display-message", "-p", "-t", target, "#{pane_id}"],
                         capture_output=True, text=True).stdout.strip() or target
    quiet = _owner_quiet_s(cfg)
    draft = read_screen(_capture(target))["draft"]
    pre, left = draft, _same(draft, line) or (held and _is_ours(draft, line))   # held: our earlier paste, folded
    if left and not owner_asked and owner_active(pid, quiet):
        return LEFT                                # never taken back: a later try presses its Enter
    if not left:
        r = subprocess.run(["tmux", "-u", "send-keys", "-t", target, "-l", line], capture_output=True)
        if r.returncode != 0:
            return "tmux refused the keys"
        sleep(_pause("AGENTRYKIT_SEND_PAUSE", 0.5))
        draft = read_screen(_capture(target))["draft"]
    busy = "" if owner_asked else owner_active(pid, quiet)
    tail = _flat(line)[-30:]
    if busy or not _is_ours(draft, line):
        # typed into an empty line, no key since, and the line ends with ours: ours misread, not the owner's
        if not owner_asked and not busy and pre == "" and draft and tail and _flat(draft).endswith(tail) \
                and not _flat(draft).endswith(_flat(line)):
            return LEFT
        return _take_back(target, line, draft, busy or "the input line changed while the message went in")
    for _ in range(SEND_ENTERS):
        subprocess.run(["tmux", "-u", "send-keys", "-t", target, "Enter"], capture_output=True)
        sleep(_pause("AGENTRYKIT_SEND_CHECK", 1.5))
        draft = read_screen(_capture(target))["draft"]
        if not draft or not _is_ours(draft, line):
            return ""                              # sent (or someone typed after it: their text is not ours to submit)
                                                   # chips still there = our paste, its Enter not taken yet
        if not owner_asked and owner_active(pid, quiet):
            break
    return LEFT


KEPT = "the input line was left as it is"      # _take_back did not delete ours: it may still be there


def pane_ident(pane: str) -> str:
    """Which chat process a pane holds now ("<pane id> <pane pid>"): a relaunched chat is a different one."""
    r = subprocess.run(["tmux", "-u", "display-message", "-p", "-t", pane, "#{pane_id} #{pane_pid}"],
                       capture_output=True, text=True)
    return (r.stdout or "").strip() if r.returncode == 0 else ""


def may_hold_ours(why: str) -> bool:
    """After this result of type_message our characters may still be on the input line (LEFT, or not taken
    back: KEPT). Such a message is queued pending: a later try presses Enter only on exactly ours, never retypes."""
    return why == LEFT or why.endswith(KEPT)


def _take_back(target: str, line: str, draft: str | None, why: str) -> str:
    """Not sent: delete our characters when the draft ends with them, else leave the draft alone and say so."""
    if draft is not None and _flat(draft).endswith(_flat(line)) and line:
        subprocess.run(["tmux", "-u", "send-keys", "-t", target, "-N", str(len(line)), "BSpace"], capture_output=True)
        return f"not sent: {why}; took the message back out"
    print(f"ak watch: not sent to {target}: {why}; {KEPT}", file=sys.stderr)
    return f"not sent: {why}; {KEPT}"


def send_line(target: str, line: str, sleep=time.sleep, cfg: dict | None = None) -> bool:
    """Type one already-clean line and submit it, checked (see _type_line). No quiet check: use type_message."""
    return not _type_line(target, line, cfg=cfg, sleep=sleep)


def send_exit(pane: str) -> bool:
    """Close an idle chat with /exit, only when its screen shows an empty input line and no running turn."""
    return not type_message(pane, "/exit", closing=True)


def _queue_path(root: Path) -> Path:
    return watch_dir(root) / "queued.json"


def _merge(texts: list[str]) -> str:
    """Messages that waited, as one: each line once, in first-seen order (a repeat says nothing new); lines of one
    notice_group (a watchdog's repeats) collapse to the newest, kept where the group first appeared."""
    pos: dict[str, int] = {}
    out: list[str] = []
    for t in texts:
        for ln in t.split("\n"):
            if not ln.strip():
                continue
            g = notice_group(ln) if ln.lstrip().startswith("- ") else ln
            if g in pos:
                out[pos[g]] = ln
            else:
                pos[g] = len(out)
                out.append(ln)
    return "\n".join(out)


def _tmux_target(cfg: dict) -> str | None:
    if (cfg_get(cfg, "lead.notify", "auto") or "auto") not in ("auto", "tmux"):
        return None
    return (cfg_get(cfg, "lead.tmux_target", "") or "") or lead_pane(cfg)


def _try_queue(root: Path, cfg: dict, text: str | None) -> str:
    """Type the waiting messages plus `text` as one message into the top chat. "" = sent (the queue empties);
    else why not, and `text` joins the queue (kept for the next tick)."""
    from agentrykit._ccommon import file_lock
    q = _queue_path(root)
    with file_lock(q.with_suffix(".lock")):
        saved = _load_state(q) if q.exists() else {}
        stamp = iso()
        held = saved.get("texts", [])
        ats = (saved.get("at", []) + [stamp] * len(held))[:len(held)]      # no stamp (older file): its age starts now
        fresh = [(t, a) for t, a in zip(held, ats) if (now() - parse_ts(a)).total_seconds() <= STALE_NOTICE_S]
        entries = fresh + ([(text, stamp)] if text else [])      # a message that waited 12 h is stale: dropped
        target = _tmux_target(cfg)
        left = saved.get("left") or {}      # what an earlier pass pasted and could not send: Enter only, never a 2nd paste
        if left and target and left.get("pane") == pane_ident(target):
            if type_message(target, left["text"], cfg=cfg, pending=True):
                _save_state(q, {"texts": [t for t, _ in entries][-50:], "at": [a for _, a in entries][-50:], "left": left})
                return "not typed now"
            entries = [e for e in entries if e[0] not in left["texts"]]
        texts = [t for t, _ in entries]
        if not texts:
            q.unlink(missing_ok=True)
            return ""
        why = type_message(target, _merge(texts), cfg=cfg) if target else "no pane"
        if not why:
            q.unlink(missing_ok=True)
            return ""
        _save_state(q, {"texts": texts[-50:], "at": [a for _, a in entries][-50:],
                        **({"left": {"text": _merge(texts), "texts": texts, "pane": pane_ident(target)}} if may_hold_ours(why) else {})})
        return "not typed now" if target else "no top chat pane"


def retry_queued(root: Path, cfg: dict) -> bool:
    """Each tick: messages the top chat's pane could not take (the owner typing, a draft) go again, merged into
    one. True when something was delivered."""
    q = _queue_path(root)
    if not q.exists() or not _tmux_target(cfg):
        return False
    if _try_queue(root, cfg, None):
        return False
    with _log_path(root).open("a") as fh:
        fh.write(f"{iso()} (queued messages typed now)\n")
    return True


def say(root: Path, cfg: dict, body: str, to: list[str], sender: str) -> None:
    """One channel post; with the channel off, the top chat hears it instead."""
    from agentrykit import channel as CH
    try:
        if CH.enabled(cfg):
            CH.post(root, body, sender=sender, to=to)
            return
    except Exception:  # noqa: BLE001 - a broken channel must not hide it
        pass
    deliver(root, cfg, body)


def deliver(root: Path, cfg: dict, text: str) -> str:
    """Send one message to the top chat. Returns where it went: tmux, command or outbox. A message the top chat's
    pane can't take now (the owner is typing there, a draft) is also queued: the watcher types it on a later tick,
    merged with anything else waiting."""
    with _log_path(root).open("a") as fh:
        fh.write(f"{iso()} {text.replace(chr(10), ' | ')}\n")
    how = cfg_get(cfg, "lead.notify", "auto") or "auto"
    if how == "command":
        cmd = cfg_get(cfg, "lead.command", "") or ""
        from agentrykit import trust
        if cmd and trust.allowed(root, cfg, "lead.command") and subprocess.run(cmd.replace("{line}", shlex.quote(text)), shell=True, cwd=root,
                                  timeout=60).returncode == 0:
            return "command"
    elif how in ("auto", "tmux") and _tmux_target(cfg):
        if not _try_queue(root, cfg, text):
            return "tmux"
    with (watch_dir(root) / "outbox.md").open("a") as fh:
        fh.write(f"## {iso()}\n{text}\n\n")
    return "outbox"


LEAD_RETRY_S = 30 * 60      # a lead pane that can't be typed into (a draft, copy-mode) this long: the top chat hears it


def lead_role_pane(cfg: dict) -> str | None:
    """The live pane of the lead's own chat (role "lead"), when the cockpit runs one."""
    try:
        from agentrykit import chatpane as CP
        ps = (CP.chat_panes(cfg) or {}).get("lead") or []
    except Exception:  # noqa: BLE001 - no cockpit, no tmux: no pane
        return None
    return next((p["pane"] for p in ps if not p["dead"]), None)


def deliver_lead(root: Path, cfg: dict, text: str, st: dict, at: _dt.datetime) -> bool:
    """Send one message to the lead's own chat. False = not now: the pane exists but can't take typing;
    it is kept and tried again, and after LEAD_RETRY_S the top chat hears it instead. No lead chat running, or
    lead.notify is not auto/tmux: the top chat's delivery (pane, command or outbox) carries it, marked for the lead."""
    pane = lead_role_pane(cfg) if (cfg_get(cfg, "lead.notify", "auto") or "auto") in ("auto", "tmux") else None
    if pane and _send_tmux(pane, text, cfg=cfg):
        with _log_path(root).open("a") as fh:
            fh.write(f"{iso()} [to lead] {text.replace(chr(10), ' | ')}\n")
        st.pop("lead_fail_since", None)
        return True
    if pane:
        since = parse_ts(st.setdefault("lead_fail_since", iso(at)))
        if (at - since).total_seconds() < LEAD_RETRY_S:
            return False
        why = "its chat would not take typing for 30 min"
    else:
        why = "its chat is not running" if (cfg_get(cfg, "lead.notify", "auto") or "auto") in ("auto", "tmux") else ""
    st.pop("lead_fail_since", None)
    deliver(root, cfg, f"{text} (for the lead{'; ' + why if why else ''})")
    return True


def _load_state(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def _save_state(path: Path, st: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, indent=1, sort_keys=True))
    os.replace(tmp, path)


def _spend_and_line(root: Path, cfg: dict, st: dict, at: _dt.datetime) -> tuple[float | None, str | None]:
    """Token reads are the costly part; do them at most every 10 min."""
    last = parse_ts(st.get("tokens_at", "")) if st.get("tokens_at") else None
    if last and (at - last).total_seconds() < 600:
        return None, None
    st["tokens_at"] = iso(at)
    try:
        from agentrykit import tokens
    except Exception:
        return None, None
    spend = line = None
    local = at.astimezone()
    try:
        from agentrykit.budget import daily_cap
        if daily_cap(cfg):
            midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
            recs = tokens.scan(tokens.transcript_dirs(root, cfg), since=midnight)
            spend = sum(r.get("usd", 0) for r in recs)
        hour = int(_num(cfg, ("watch.daily_line_hour", "watcher.daily_line_hour"), 9))
        if hour >= 0 and local.hour >= hour and st.get("daily_done") != local.strftime("%Y-%m-%d"):
            line = tokens.daily_line(root, cfg, "24h")
            st["daily_done"] = local.strftime("%Y-%m-%d")
    except Exception as e:  # a parsing problem must not stop the watcher
        print(f"ak watch: tokens: {e}", file=sys.stderr)
    return spend, line


def run_once(root: Path, cfg: dict | None = None, *, at: _dt.datetime | None = None,
             dry_run: bool = False, **inputs) -> str | None:
    """One tick: read, decide, maybe deliver. Returns the message sent (or due, with dry_run)."""
    cfg = cfg if cfg is not None else load_config(root)
    at = at or now()
    sp = watch_dir(root) / "state.json"
    st = _load_state(sp)
    if "spend_usd" not in inputs and "daily_line" not in inputs:
        inputs["spend_usd"], inputs["daily_line"] = _spend_and_line(root, cfg, st, at)
    new = tick(root, cfg, st, at=at, **inputs)
    pending: list = st.setdefault("pending", [])
    for k, text, u, to in new:
        pending.append({"text": text, "urgent": bool(u), "at": iso(at), **({"to": "lead"} if to == "lead" else {}),
                        **({"owner": True} if k.startswith("daily:") else {}), **_ticket_of(k)})
    pending[:] = [p if isinstance(p, dict) else {"text": str(p), "urgent": False} for p in pending]
    pending[:] = settled_dropped(pending, st.get("board"))   # the ticket moved on (done, closed): unsaid
    pending[:] = squash([p for p in pending if p.get("to", "top") == "top"], at) + \
        squash([p for p in pending if p.get("to", "top") == "lead"], at)     # stale dropped, repeats one line
    # quiet hours hold only what is for the owner (the daily $/merge line; everything when lead.notify is
    # "command", the owner's own channel). The top chat and the lead are agents: they hear it at any hour.
    quiet = in_quiet_hours(cfg, at)
    owner_channel = (cfg_get(cfg, "lead.notify", "auto") or "auto") == "command"
    window = _num(cfg, ("lead.digest_minutes",), 15) * 60
    sent = None
    if not dry_run:
        retry_queued(root, cfg)          # what the top chat's pane could not take on an earlier tick
    # one digest per chat: the top chat ("last_sent") and, with a separate lead, the lead's own chat
    for to, last_key in (("top", "last_sent"), ("lead", "last_sent_lead")):
        due = [p for p in pending if p.get("to", "top") == to
               and (p["urgent"] or not quiet or not (owner_channel or p.get("owner")))]
        urgent = any(p["urgent"] for p in due)
        last = parse_ts(st.get(last_key, "")) if st.get(last_key) else None
        if not due or not (urgent or last is None or (at - last).total_seconds() >= window):
            continue
        msg = compose([render(p) for p in due])
        sent = msg if sent is None else f"{sent}\n{msg}"
        if dry_run:
            continue
        if to == "lead" and not deliver_lead(root, cfg, msg, st, at):
            continue                         # the lead's pane can't take it now: kept, tried again next tick
        if to == "top":
            deliver(root, cfg, msg)
        st["pending"] = pending = [p for p in pending if p not in due]
        st[last_key] = iso(at)
    if not dry_run:
        st["last_tick"] = iso(at)
        _save_state(sp, st)
    return sent


def nothing_to_dispatch(root: Path) -> bool:
    """No ticket waits for a chat or has one, so a pass would decide nothing. A parked one is woken here when its
    time has come. A board that cannot be read is the dispatcher's to say."""
    from agentrykit import board as B
    try:
        b = B.board_for(root)
        if b.wake_parked():
            return False
        has = {t["status"] for t in b.all()}
    except Exception:  # noqa: BLE001
        return False
    return not b.last_unreadable and has <= {"review", "blocked", "parked", "done"}


def dispatch_once(root: Path) -> None:
    """The dispatch duty: B's `ak dispatch` (it takes its own non-blocking lock, so this is safe)."""
    if nothing_to_dispatch(root):
        return
    try:
        from agentrykit import dispatch
    except Exception:
        return
    try:
        if dispatch.only_waits(root):
            return
    except Exception:  # noqa: BLE001 - the dispatcher says what is wrong
        pass
    env = dict(_util.env_for(root), PYTHONPATH=_kit_path())
    try:
        r = subprocess.run([sys.executable, "-m", "agentrykit", "dispatch"], cwd=root, env=env,
                           capture_output=True, text=True, timeout=300)
        if r.returncode not in (0, None) and r.stderr.strip():
            print(f"ak watch: dispatch: {r.stderr.strip().splitlines()[-1]}", file=sys.stderr)
    except subprocess.TimeoutExpired:
        print("ak watch: dispatch took over 5 min", file=sys.stderr)


HOUSEKEEP_EVERY_SEC = 3600


def housekeep(root: Path, cfg: dict, *, at: float | None = None) -> list[str]:
    """Archive done tickets past their days and prune merged, clean, idle worktrees, at most once an hour
    (TEAM-15: before, both waited for someone to remember `ak board archive` / `ak wt prune`).
    The same rules as those commands; `watch.housekeeping = false` turns it off. Returns what it did."""
    if cfg_get(cfg, "watch.housekeeping", True) is False:
        return []
    at = time.time() if at is None else at
    stamp = watch_dir(root) / "housekeeping.at"
    try:
        if at - float(stamp.read_text().strip() or 0) < HOUSEKEEP_EVERY_SEC:
            return []
    except (OSError, ValueError):
        pass
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.write_text(f"{at}\n")
    from agentrykit import board as B
    from agentrykit import worktree as WT
    did = [f"archived {t}" for t in B.board_for(root, cfg).archive()]
    if (root / ".git").exists():     # no worktrees to prune in a non-git project
        did += [f"{what}: {path}" for path, what in WT.prune(root, cfg=cfg) if what in ("removed", "pruned (missing)")]
    if did:
        log_event(root, "housekeeping", did=did)
    return did


def duties_once(root: Path, cfg: dict) -> None:
    """Plugin duties that are due, each as a subprocess (a plugin cannot take the watcher down).
    Off with watch.plugin_duties = false; nothing at all without plugins.json."""
    try:
        from agentrykit import plugin_api as PA
        if PA.plugins_disabled() or not PA.registry_path().is_file():
            return
        PA.loaded(root, refresh=True)  # pick up `ak plugin enable|disable` without a restart
        PA.run_due(root, cfg)
    except Exception as e:
        print(f"ak watch: plugin duties: {type(e).__name__}: {e}", file=sys.stderr)


def usage_once(root: Path, cfg: dict) -> list[str]:
    """(agentrykit/usagewatch.py) Read the login's /usage in the background (every usage.read_every_min, with
    backoff), and tell the top chat once when it is at usage.all_busy_pct of its 5 hours, and once when it has room
    again."""
    from agentrykit import board as B
    from agentrykit import usagewatch as UW
    UW.tick([cfg])
    did = UW.notify_once(root, cfg, B.kit_state_dir(root, cfg))
    if did:
        log_event(root, "usage", did=did)
    return did


def keep_chats_once(root: Path, cfg: dict, redispatch: bool = False) -> list[str]:
    """Keep the roles' own chats running (logins.keep). Returns what it told the top chat."""
    from agentrykit import logins
    return logins.get().keep(root, cfg, redispatch)


def keep_top_once(root: Path, cfg: dict) -> list[str]:
    """A stopped chat (Ctrl+Z, kill -STOP) gets SIGCONT; a top chat whose pane died comes back in its own
    tab, left of the board, resuming the same chat (agentrykit.cockpit.keep_top). Said to the log only."""
    from agentrykit import cockpit as CK
    did = CK.keep_top(root, cfg)
    if did:
        log_event(root, "top chat", did=did)
    return did


PROMPT_WAIT_S = 600
PROMPT_CHECK_S = 300
_PROMPT_Q = re.compile(r"Do you want to (proceed|make this edit|create|allow|run|overwrite|delete|fetch|use)\b")
_PROMPT_YES = re.compile(r"^[\s│|]*❯\s*1\.\s*Yes\b")
_PROMPT_FOOT = re.compile(r"Enter to confirm|Esc to cancel", re.I)
_CHOICE_FOOT = re.compile(r"Enter to select", re.I)
_PROMPT_CURSOR = re.compile(r"^[\s│|]*❯\s*\S")
_PROMPT_HEAD = re.compile(r"\?|found|trust", re.I)


def pending_prompt(screen: str) -> str | None:
    """The question when the bottom of a chat's screen shows a pending interactive prompt, else None: a
    permission prompt (the question, and a selected "❯ 1. Yes" just below it), or any Claude Code dialog with a
    live option cursor above its "Enter to confirm · Esc to cancel" footer ("New MCP server found", trust this
    folder, ...). A prompt quoted higher up, above a live input line, is not one. `screen` may carry styles
    (`capture-pane -e`): with them the kit saw no question at all in the top chats."""
    lines = [_SGR.sub("", x).replace("\xa0", " ") for x in (screen or "").splitlines()]
    lines = [x for x in lines if x.strip()][-40:]
    if _live_box([x.strip() for x in lines]):
        return None
    for i, x in enumerate(lines):
        if _PROMPT_Q.search(x) and any(_PROMPT_YES.search(y) for y in lines[i + 1:i + 5]):
            ctx = [y for y in lines[max(0, i - 6):i + 1] if y.strip(" ─━│╭╮╰╯")]
            return " ".join(" ".join(ctx).replace("│", " ").split())[-300:]
    foot = next((i for i in range(len(lines) - 1, max(-1, len(lines) - 4), -1) if _PROMPT_FOOT.search(lines[i])), None)
    if foot is not None:
        win = lines[max(0, foot - 14):foot]
        cur = [j for j, y in enumerate(win) if _PROMPT_CURSOR.search(y)]
        if cur:
            body = [y for y in win[:cur[-1] + 1] if y.strip(" ─━│╭╮╰╯")]
            head = next((y for y in body if _PROMPT_HEAD.search(y)), body[0])
            choice = win[cur[-1]].replace("❯", "").strip(" │|")
            return " ".join(f"{head.replace('│', ' ')} (selected: {choice})".split())[-300:]
    return None


def own_choice(screen: str) -> bool:
    """The open dialog is a question the chat itself asks (AskUserQuestion), not one of Claude Code's own."""
    lines = [_SGR.sub("", x) for x in (screen or "").splitlines() if x.strip()]
    return bool(pending_prompt(screen)) and any(_CHOICE_FOOT.search(x) for x in lines[-4:])


def prompt_plan(seen: dict, now: float, state: dict, wait: float = PROMPT_WAIT_S) -> tuple[dict, list]:
    """seen: {pane: question} showing a prompt now -> (new state, panes to report). Each prompt once."""
    nxt, due = {}, []
    for pane, sig in seen.items():
        old = state.get(pane)
        e = dict(old) if old and old.get("sig") == sig else {"sig": sig, "since": now, "posted": False}
        if not e["posted"] and now - e["since"] >= wait:
            e["posted"] = True
            due.append(pane)
        nxt[pane] = e
    return nxt, due


def stuck_prompts_once(root: Path, cfg: dict, *, now: float | None = None, panes=None, capture=None) -> list[str]:
    """A worker chat that has shown an interactive prompt (permission, MCP server, trust) for 10+ minutes is waiting on nobody: tell the lead once
    per prompt (every 5 min a look at each worker pane; never answers a prompt itself). Off with
    watch.stuck_prompts = false."""
    if cfg_get(cfg, "watch.stuck_prompts", True) is False:
        return []
    now = time.time() if now is None else now
    f = watch_dir(root) / "prompts.json"
    st = _load_state(f)
    if panes is None and now - float(st.get("_at", 0)) < PROMPT_CHECK_S:
        return []
    from agentrykit import launch as L
    rows = L.running_workers(cfg) if panes is None else panes
    capture = capture or (lambda p: subprocess.run(["tmux", "-u", "capture-pane", "-p", "-t", p],
                                                   capture_output=True, text=True).stdout or "")
    seen, info = {}, {}
    for r in rows or []:
        if not r.get("pane") or str(r["pane"]).startswith("pid:"):    # a headless run has no screen
            continue
        q = pending_prompt(capture(r["pane"]))
        if q:
            seen[r["pane"]], info[r["pane"]] = q, r
    nxt, due = prompt_plan(seen, now, {k: v for k, v in st.items() if k != "_at"})
    said = []
    for pane in due:
        r = info[pane]
        mins = int((now - nxt[pane]["since"]) // 60)
        said.append(f"{r.get('name') or r.get('role') or 'a chat'} ({r.get('ticket') or 'no ticket'}, pane {pane}) "
                    f"has shown a prompt for {mins}+ min: \"{nxt[pane]['sig'][-160:]}\". Answer it in the "
                    "pane or tell the chat what to do; the kit does not answer prompts.")
    nxt["_at"] = now
    f.parent.mkdir(parents=True, exist_ok=True)
    _save_state(f, nxt)
    if said:
        deliver(root, cfg, "Chat stuck on a prompt: " + " | ".join(said))
    return said


NUDGE_TEXT = "check your background job output and continue; hand back if done"
NUDGE_EVERY_S = 3600       # at most one nudge per ticket per hour


def _send_nudge(pane: str, text: str, cfg: dict) -> str:
    """Type the nudge into an idle worker pane. "" = sent, else why not. The input line must be empty on two looks
    and no turn running (send_problem, closing=True: a busy chat is not nudged); only then C-u clears the box,
    the text goes in with -l and Enter separately (_type_line). A person's draft is never touched: send_problem
    refuses before C-u."""
    why = send_problem(pane, closing=True, cfg=cfg)
    if why:
        return why
    subprocess.run(["tmux", "-u", "send-keys", "-t", pane, "C-u"], capture_output=True)
    return _type_line(pane, text, cfg=cfg)


def idle_nudge_once(root: Path, cfg: dict, *, at: _dt.datetime | None = None, tickets: list[dict] | None = None,
                    panes=None, capture=None, send=None, slots_st: dict | None = None,
                    paused: bool | None = None) -> list[str]:
    """An in-progress ticket silent for watch.stalled_minutes (30) whose worker pane sits idle at an empty
    prompt (often '1 shell still running' after its background job ended) gets one line typed into that pane:
    NUDGE_TEXT. At most once per ticket per hour (state in nudges.json); the "silent" alert to the top chat still
    goes as before (tick). Off with watch.idle_nudge = false. Returns the tickets nudged. Silence counts as in
    tick (_silent_since: not while its merge is at the gate). The text ends "(T-n, HH:MM)" so it differs every
    time (one fixed line became Claude Code's grey suggested prompt and looked like an unsent nudge)."""
    if cfg_get(cfg, "watch.idle_nudge", True) is False:
        return []
    from agentrykit import watchdogs as _WD
    if _WD._paused(root) if paused is None else paused:
        return []       # a paused project's chats are left alone (dispatch: "this project is paused")
    stuck_min = _num(cfg, ("watch.stalled_minutes",), _num(cfg, ("watcher.stuck_ticket_hours",), 3) * 60)
    if not stuck_min:
        return []
    at = at or now()
    tickets = board_tickets(root) if tickets is None else tickets
    working = [t for t in tickets or [] if t.get("status") == "in-progress"]
    if not working:
        return []
    quiet = _silent_since(root, at, working, slot_status(root, cfg) if slots_st is None else slots_st)
    silent = [t for t in working if _quiet_for(quiet[t["id"]], at).total_seconds() >= stuck_min * 60]
    if not silent:
        return []
    f = watch_dir(root) / "nudges.json"
    st = _load_state(f)
    ts = at.timestamp()
    st = {k: v for k, v in st.items() if isinstance(v, (int, float)) and ts - v < NUDGE_EVERY_S}
    if panes is None:
        from agentrykit import launch as L
        panes = L.running_workers(cfg)
    capture = capture or _capture
    send = send or (lambda p, text: _send_nudge(p, text, cfg))
    from agentrykit import board as _B
    tkey = _B.key_of(root)
    done = []
    for t in silent:
        tid = t["id"]
        if tid in st:
            continue
        names = {tid, _B.shown(tid, tkey)}
        rows = [r for r in panes or [] if r.get("ticket") in names
                and r.get("pane") and not str(r["pane"]).startswith("pid:")]    # a headless run has no screen
        if len(rows) != 1:
            continue
        pane = rows[0]["pane"]
        seen = read_screen(capture(pane))
        if seen["draft"] != "" or seen["busy"]:      # typed text, a dialog, or a running turn: leave it
            continue
        why = send(pane, f"{NUDGE_TEXT} ({_B.shown(tid, tkey)}, {at.astimezone():%H:%M})")
        if why:
            continue
        st[tid] = ts
        done.append(tid)
        log_event(root, "idle nudge", ticket=tid, pane=pane)
    f.parent.mkdir(parents=True, exist_ok=True)
    _save_state(f, st)
    return done


def _sync_problem_file(state: Path) -> Path:
    return Path(state) / "board-sync-problem.txt"


def sync_problem(state: Path) -> str:
    """Why the last `ak board sync` the watcher ran failed, or "" when it worked (shown by `ak status`)."""
    try:
        return _sync_problem_file(state).read_text().strip()
    except OSError:
        return ""


def shared_board_once(root: Path, cfg: dict, state: Path | None = None) -> str:
    """`ak board sync --if-due` as a subprocess when board.shared = github and board.sync_minutes > 0
    (gh is slow and can hang; it must not stall the watcher's own loop for long).
    Returns a line to report: a failure the first time it is seen (and when its message changes), and the
    recovery; "" otherwise. The standing failure is kept in <state>/board-sync-problem.txt."""
    if cfg_get(cfg, "board.shared", "none") != "github" or not cfg_get(cfg, "board.sync_minutes", 0):
        return ""
    try:
        r = subprocess.run([sys.executable, "-m", "agentrykit", "board", "sync", "--if-due"], cwd=root,
                           env=dict(os.environ, PYTHONPATH=_kit_path()), capture_output=True, text=True, timeout=300)
        lines = [x.strip() for x in ((r.stderr or "") + "\n" + (r.stdout or "")).splitlines() if x.strip()]
        problem = "" if r.returncode == 0 else (lines[-1] if lines else f"exit code {r.returncode}")[:200]
    except (OSError, subprocess.TimeoutExpired) as e:
        problem = f"{type(e).__name__}: {e}"[:200]
    if state is None:
        from agentrykit import board as B
        state = B.kit_state_dir(root)
    before, f = sync_problem(state), _sync_problem_file(state)
    try:
        if problem:
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(problem + "\n")
        elif before:
            f.unlink()
    except OSError:
        pass
    if problem and problem != before:
        return f"board sync failed: {problem} (the shared board is not up to date; try `ak board sync`)"
    return "board sync works again" if before and not problem else ""


# ---------------------------------------------------------------- the process

def _kit_path() -> str:
    kit = str(Path(__file__).resolve().parent.parent)
    cur = os.environ.get("PYTHONPATH", "").split(os.pathsep)
    return os.pathsep.join([kit] + [x for x in cur if x and x != kit])     # once: each start would add it again


def running_pid(root: Path) -> int | None:
    """The watcher's pid if one holds the lock on <state>/watch/pid, else None."""
    f = watch_dir(root) / "pid"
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


RESTART = 75     # run() asks _cmd_watch to exec itself afresh: the kit's commit moved


def kit_head() -> str:
    """The commit the kit checkout is on, "" when it is not a clone of its own (a wheel install): such a kit
    never moves under a running watcher."""
    from agentrykit import selfupdate
    kit = selfupdate.kit_dir()
    return selfupdate._out(kit, "rev-parse", "HEAD") if selfupdate._own_checkout(kit) else ""


def restart_due(started: str, cfg: dict | None, said: dict) -> bool:
    """Time to exec the new code: the kit's HEAD is no longer `started`, the new code imports, and the moment is
    quiet (called between ticks, so no delivery is in flight; the owner has not used the top pane lately)."""
    if not started:
        return False
    from agentrykit import selfupdate
    kit = selfupdate.kit_dir()
    head = selfupdate._out(kit, "rev-parse", "HEAD")
    from agentrykit import logins
    if (not head or head == started) and not logins.changed():
        return False
    if said.get("broken") == head:      # this commit does not import: stay on the old code until the next one
        return False
    pane = lead_pane(cfg) if cfg else None
    if pane and owner_active(pane, _owner_quiet_s(cfg)):
        return False
    r = subprocess.run([sys.executable, "-P", "-c", "import agentrykit.watcher, agentrykit.cli"],
                       env=dict(os.environ, PYTHONPATH=_kit_path()), capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        said["broken"] = head
        tail = (r.stderr or "").strip().splitlines()[-1:] or ["?"]
        print(f"ak watch: the kit moved to {head[:9]} but it does not import ({tail[0]}); staying on {started[:9]}",
              file=sys.stderr, flush=True)
        return False
    print("ak watch: the add-on changed; restarting on it" if head == started else
          f"ak watch: the kit moved {started[:9]} -> {head[:9]}; restarting on the new code",
          file=sys.stderr, flush=True)
    return True


def _say_shared(root: Path, cfg: dict) -> None:
    told = shared_board_once(root, cfg)
    if told:
        print(f"ak watch: {told}", file=sys.stderr, flush=True)


def run(root: Path, interval: float | None = None, *, max_ticks: int | None = None,
        dispatch: bool = True) -> int:
    """The loop: tick, deliver, dispatch, sleep. A second copy exits at once (flock on the pid file).
    Returns RESTART when the kit's commit moved since it started: the caller execs the new code."""
    f = watch_dir(root) / "pid"
    fd = os.open(f, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        print("ak watch: already running for this project")
        return 0
    stop = {"now": False}
    code = 0

    def _term(_sig, _frm):
        stop["now"] = True
    old = signal.signal(signal.SIGTERM, _term)
    try:
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode())
        n = 0
        cfg: dict | None = None
        said = ""

        broke: dict[str, str] = {}
        started, kit_said = kit_head(), {}     # the kit commit this watcher runs

        def _guard(what: str, fn, *args) -> None:
            # one broken step must not end the watcher: say what broke once (again if it changes) and go on
            try:
                fn(*args)
                broke.pop(what, None)
            except Exception as e:
                msg = f"{type(e).__name__}: {e}"
                if broke.get(what) != msg:
                    broke[what] = msg
                    print(f"ak watch: {what}: {msg}", file=sys.stderr, flush=True)

        while not stop["now"]:
            try:
                cfg = load_config(root)  # picks up `ak config set` without a restart
                said = ""
            except Exception as e:  # a typo in the config: keep the last good one, say it once
                if str(e) != said:
                    said = str(e)
                    print(f"ak watch: {said}\n  {'still running on the last good config' if cfg else 'waiting'}"
                          " until it is fixed", file=sys.stderr, flush=True)
            try:
                if n and restart_due(started, cfg, kit_said):
                    code = RESTART
                    break
            except (OSError, subprocess.SubprocessError):     # git or the import check hung: try next tick
                pass
            if cfg is not None:
                _guard("idle nudge", idle_nudge_once, root, cfg)    # before the "silent" alert
                _guard("tick", run_once, root, cfg)
                if dispatch and cfg_get(cfg, "watch.dispatch", True) is not False:
                    _guard("dispatch", dispatch_once, root)
                _guard("duties", duties_once, root, cfg)
                _guard("usage", usage_once, root, cfg)
                _guard("chats", keep_chats_once, root, cfg,
                       dispatch and cfg_get(cfg, "watch.dispatch", True) is not False)
                _guard("top chat", keep_top_once, root, cfg)
                _guard("stuck prompts", stuck_prompts_once, root, cfg)
                from agentrykit import logins
                _guard("the chats' login", logins.get().watch_chats, root, cfg)
                _guard("main check", _main_check_poll, root, cfg)    # an async main check's result
                from agentrykit import merge as _merge
                _guard("dead merges", _merge.reap_dead_merges, root, cfg)    # note and re-queue a merge that died
                _guard("housekeeping", housekeep, root, cfg)
                _guard("shared board", _say_shared, root, cfg)
                _guard("watchdogs", _watchdogs, root, cfg)
                from agentrykit import reap as _reap, sweep as _sweep   # both off unless enabled
                _guard("reap", _reap.watch_duty, root, cfg)
                _guard("sweep", _sweep.watch_duty, root, cfg)
            n += 1
            if max_ticks is not None and n >= max_ticks:
                break
            wait = interval or _num(cfg or {}, ("watch.tick_seconds", "watcher.interval_sec"), 60)
            end = time.monotonic() + wait
            while not stop["now"] and time.monotonic() < end:
                time.sleep(min(1.0, end - time.monotonic()))
                if cfg is not None:
                    _guard("watchdogs", _watchdogs, root, cfg)    # the memory guard checks every 20 s
    except KeyboardInterrupt:
        pass
    finally:
        signal.signal(signal.SIGTERM, old)
        os.ftruncate(fd, 0)
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    return code


def _main_check_poll(root: Path, cfg: dict) -> None:
    from agentrykit import dayrules, maincheck
    maincheck.poll_once(root, cfg)
    maincheck.night_once(root, cfg)        # the night's full run
    dayrules.night_once(root, cfg)         # the long runs that did not start by day
    maincheck.unchecked_once(root, cfg)    # retry a deferral, escalate main left unchecked


def _watchdogs(root: Path, cfg: dict) -> None:
    from agentrykit import watchdogs
    watchdogs.run_due(root, cfg)


def start(root: Path, wait_sec: float = 5.0) -> str:
    """Start the watcher in the background (detached, own session). `ak up` calls this."""
    pid = running_pid(root)
    if pid:
        return f"watcher already running (pid {pid})"
    out = _log_path(root).with_name("watch.out")
    env = dict(_util.env_for(root), PYTHONPATH=_kit_path())
    with out.open("a") as fh:
        p = subprocess.Popen([sys.executable, "-m", "agentrykit", "watch", "run"], cwd=root, env=env,
                             stdin=subprocess.DEVNULL, stdout=fh, stderr=fh, start_new_session=True)
    end = time.monotonic() + wait_sec
    while time.monotonic() < end:
        if running_pid(root) == p.pid:
            return f"started the watcher (pid {p.pid})"
        if p.poll() is not None:
            return f"watcher exited at once (code {p.returncode}); see {out}"
        time.sleep(0.05)
    return f"started the watcher (pid {p.pid}), not confirmed yet"


def stop(root: Path, wait_sec: float = 10.0) -> str:
    """Stop the watcher by the pid it recorded (never by pattern). `ak down` calls this."""
    pid = running_pid(root)
    if not pid:
        return "watcher not running"
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return "watcher not running"
    end = time.monotonic() + wait_sec
    while time.monotonic() < end:
        if not running_pid(root):
            return f"stopped the watcher (pid {pid})"
        time.sleep(0.05)
    return f"watcher (pid {pid}) did not stop within {wait_sec:g}s"


def status_text(root: Path) -> str:
    pid = running_pid(root)
    st = _load_state(watch_dir(root) / "state.json")
    pend = squash(settled_dropped([dict(p) for p in st.get("pending", []) if isinstance(p, dict)], st.get("board")),
                  now())   # what would be typed
    lines = [f"watcher {'running (pid %d)' % pid if pid else 'not running'}; last tick "
             f"{st.get('last_tick', 'never')}; last message {st.get('last_sent', 'never')}; {len(pend)} waiting"]
    for p in pend[:MAX_LINES]:
        lines.append("  waiting: " + (render(p) if isinstance(p, dict) else str(p)))
    log = _log_path(root)
    if log.exists():
        for line in log.read_text().splitlines()[-5:]:
            lines.append("  sent " + line)
    return "\n".join(lines)


# ---------------------------------------------------------------- service unit

def unit_name(root: Path) -> str:
    import re
    return "agentrykit-watch-" + (re.sub(r"[^a-z0-9]+", "-", root.name.lower()).strip("-") or "project") + ".service"


def unit_text(root: Path) -> str:
    from agentrykit import util as _util
    kit = Path(__file__).resolve().parent.parent
    return (
        "[Unit]\n"
        f"Description=AgentryKit watcher for {root.name}\n\n"
        + _util.unit_service(f"{sys.executable} -m agentrykit watch run",
                             {"PYTHONPATH": str(kit), "AGENTRYKIT_ROOT": str(root)}, root)
        + "\n[Install]\nWantedBy=default.target\n"
    )


def write_unit(root: Path, dest_dir: Path | None = None) -> Path:
    d = dest_dir or Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd" / "user"
    d.mkdir(parents=True, exist_ok=True)
    f = d / unit_name(root)
    f.write_text(unit_text(root))
    return f


# ---------------------------------------------------------------- CLI

def _cmd_watch(a) -> int:
    root = repo_root()
    c = a.watch_cmd
    if c == "unit":
        f = write_unit(root)
        print(f"wrote {f}\nstart it with: systemctl --user daemon-reload && systemctl --user enable --now {f.name}")
        return 0
    if c == "status":
        print(status_text(root))
        return 0
    if c == "start":
        print(start(root))
        return 0 if running_pid(root) else 1
    if c == "stop":
        msg = stop(root)
        print(msg)
        return 1 if "did not stop" in msg else 0
    if c == "clear":
        n = clear(root)
        print(f"cleared {n} waiting notice{'s' if n != 1 else ''}" if n else "nothing waiting")
        return 0
    if c == "tick":
        line = run_once(root, dry_run=a.dry_run)
        print(line or "nothing actionable")
        return 0
    code = run(root, a.interval)
    if code == RESTART:     # same pid, same log, same unit: the lock was let go above, the new code takes it
        sys.stdout.flush()
        sys.stderr.flush()
        kit = str(Path(__file__).resolve().parent.parent)
        if kit not in os.environ.get("PYTHONPATH", "").split(os.pathsep):
            os.environ["PYTHONPATH"] = _kit_path()
        os.execv(sys.executable, [sys.executable, "-m", "agentrykit", "watch", "run"]
                 + (["--interval", str(a.interval)] if a.interval else []))
    return code


def register(sub) -> None:
    p = sub.add_parser("watch", help="the one watcher: wakes the top chat only for actionable events")
    p.add_argument("watch_cmd", nargs="?", choices=("run", "start", "stop", "status", "tick", "unit", "clear"),
                   default="run", help="run (foreground loop, default), start/stop (background, pid file), status, "
                        "tick (one pass), unit (write a systemd user unit), clear (drop every waiting notice)")
    p.add_argument("--dry-run", action="store_true", help="with tick: print what would be sent, change nothing")
    p.add_argument("--interval", type=float, default=None, help="seconds between ticks (watch.tick_seconds)")
    p.set_defaults(func=_cmd_watch)
