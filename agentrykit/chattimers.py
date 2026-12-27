"""The timers a chat set for itself, read from its transcript. Claude Code keeps them inside the chat:
while the chat is closed none of them fires. So the machine ticker looks here when a chat is closed, and starts the
chat when one of its timers is due.

Read from the results Claude Code writes down: a created timer ("nextFireAt"), a cancelled one ("Cancelled job"),
the next pass of a self-paced loop ("scheduledFor", 0 = the loop ended)."""
from __future__ import annotations

import datetime as _dt
import json
from pathlib import Path

EXPIRE_DAYS = 30        # Claude Code drops a recurring timer after this
_MARKS = (b'"nextFireAt"', b'Cancelled job', b'"scheduledFor"', b'"CronCreate"', b'"ScheduleWakeup"')


def _field(text: str, lo: int, hi: int) -> set[int]:
    out: set[int] = set()
    for part in text.split(","):
        rng, _, step = part.partition("/")
        a, _, b = rng.partition("-")
        first = lo if a == "*" else int(a)
        last = hi if a == "*" or (step and not b) else int(b or a)
        out.update(range(first, last + 1, int(step or 1)))
    return out


def next_fire(cron: str, after: _dt.datetime) -> _dt.datetime | None:
    """The first minute after `after` (local time) that a 5-field cron line names; None: never, or unreadable."""
    try:
        mi, ho, dom, mon, dow = cron.split()
        mins, hours, doms, mons = _field(mi, 0, 59), _field(ho, 0, 23), _field(dom, 1, 31), _field(mon, 1, 12)
        dows = {d % 7 for d in _field(dow, 0, 7)}
    except ValueError:
        return None
    start = after.astimezone().replace(second=0, microsecond=0) + _dt.timedelta(minutes=1)
    for n in range(EXPIRE_DAYS + 1):
        day = (start + _dt.timedelta(days=n)).date()
        by_dom, by_dow = day.day in doms, day.isoweekday() % 7 in dows
        if day.month not in mons or not (by_dom or by_dow if dom != "*" and dow != "*" else by_dom and by_dow):
            continue
        for h in sorted(hours):
            for m in sorted(mins):
                t = _dt.datetime(day.year, day.month, day.day, h, m).astimezone()
                if t >= start:
                    return t
    return None


def _when(d: dict) -> _dt.datetime | None:
    try:
        return _dt.datetime.fromisoformat(str(d.get("timestamp")).replace("Z", "+00:00"))
    except ValueError:
        return None


def pending(f: Path, since: _dt.datetime) -> list[dict]:
    """The timers in transcript `f` that were still to come at `since`, soonest first: [{id, due, prompt}]."""
    asked: dict[str, dict] = {}
    timers: dict[str, dict] = {}
    try:
        with open(f, "rb") as fh:
            for raw in fh:
                if not any(m in raw for m in _MARKS):
                    continue
                try:
                    d = json.loads(raw)
                except ValueError:
                    continue
                content = (d.get("message") or {}).get("content") if isinstance(d, dict) else None
                blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
                for b in blocks:
                    if b.get("type") == "tool_use" and b.get("name") in ("CronCreate", "ScheduleWakeup"):
                        asked[str(b.get("id"))] = b.get("input") or {}
                r = d.get("toolUseResult")
                if not isinstance(r, dict):
                    continue
                ask = next((asked[i] for i in (str(b.get("tool_use_id")) for b in blocks) if i in asked), {})
                if "scheduledFor" in r:             # one loop per chat: its newest answer counts
                    timers.pop("loop", None)
                    if r["scheduledFor"]:
                        timers["loop"] = {"due": r["scheduledFor"], "prompt": ask.get("prompt", "")}
                elif r.get("id") and "nextFireAt" in r:
                    timers[str(r["id"])] = {"due": r["nextFireAt"], "prompt": ask.get("prompt", ""), "set": _when(d),
                                            "cron": str(ask.get("cron") or "") if r.get("recurring") else ""}
                elif r.get("id") and any("Cancelled job" in json.dumps(b.get("content")) for b in blocks):
                    timers.pop(str(r["id"]), None)
    except OSError:
        return []
    out = []
    for tid, t in timers.items():
        try:
            due = _dt.datetime.fromtimestamp(t["due"] / 1000, _dt.timezone.utc)
        except (TypeError, ValueError, OverflowError, OSError):
            continue
        if due <= since and t.get("cron"):
            nxt = next_fire(t["cron"], since)
            if nxt is None or t["set"] and nxt - t["set"] > _dt.timedelta(days=EXPIRE_DAYS):
                continue
            due = nxt
        if due > since:
            out.append({"id": tid, "due": due.astimezone().isoformat(timespec="seconds"), "prompt": str(t["prompt"])})
    return sorted(out, key=lambda t: _dt.datetime.fromisoformat(t["due"]))
