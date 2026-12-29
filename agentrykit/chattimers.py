"""The timers a chat set for itself, read from its transcript. Claude Code keeps them inside the chat:
while the chat is closed none of them fires. So the machine ticker looks here when a chat is closed, and starts the
chat when one of its timers is due.

Read from the results Claude Code writes down: a created timer ("nextFireAt"), a cancelled one ("Cancelled job"),
the next pass of a self-paced loop ("scheduledFor", 0 = the loop ended); and from the lists it writes of all of them:
the timers a chat takes along through a compaction or into a new session ("session_cron_carry": there the
request itself is in an older transcript or not to be found) and the answer to CronList ("jobs")."""
from __future__ import annotations

import datetime as _dt
import json
from pathlib import Path

EXPIRE_DAYS = 30        # Claude Code drops a recurring timer after this
_MARKS = (b'"nextFireAt"', b'Cancelled job', b'"scheduledFor"', b'"CronCreate"', b'"ScheduleWakeup"',
          b'"session_cron_carry"', b'"jobs"')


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


def _listed(j: dict) -> dict:
    """A timer from one of Claude Code's own lists; the carried one has no due time, only its cron line and birth."""
    cron, due, born = str(j.get("cron") or ""), j.get("nextFireAt"), None
    if j.get("createdAt"):
        try:
            born = _dt.datetime.fromtimestamp(j["createdAt"] / 1000, _dt.timezone.utc)
        except (TypeError, ValueError, OverflowError, OSError):
            pass
    if due is None and born:
        first = next_fire(cron, born)
        due = first.timestamp() * 1000 if first else None
    return {"due": due, "prompt": j.get("prompt", ""), "set": born, "line": cron, "cron": cron if j.get("recurring") else ""}


def pending(f: Path, since: _dt.datetime, lost: list[str] | None = None) -> list[dict]:
    """The timers in transcript `f` that were still to come at `since`, soonest first: [{id, due, prompt, cron}].
    `lost` takes a line for each one whose time can't be worked out: closing the chat would lose it."""
    lost = [] if lost is None else lost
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
                att = d.get("attachment")
                if isinstance(att, dict) and att.get("type") == "session_cron_carry":
                    timers.update({str(j["id"]): _listed(j) for j in att.get("tasks") or []
                                   if isinstance(j, dict) and j.get("id")})
                    continue
                r = d.get("toolUseResult")
                if not isinstance(r, dict):
                    continue
                ask = next((asked[i] for i in (str(b.get("tool_use_id")) for b in blocks) if i in asked), {})
                if isinstance(r.get("jobs"), list):         # CronList: all there are now, but for the loop
                    known = timers
                    timers = {k: t for k, t in known.items() if k == "loop"}
                    for j in r["jobs"]:
                        if isinstance(j, dict) and j.get("id"):
                            t = _listed(j)
                            t["set"] = t["set"] or known.get(str(j["id"]), {}).get("set")
                            timers[str(j["id"])] = t
                elif "scheduledFor" in r:             # one loop per chat: its newest answer counts
                    timers.pop("loop", None)
                    if r["scheduledFor"]:
                        timers["loop"] = {"due": r["scheduledFor"], "prompt": ask.get("prompt", "")}
                elif r.get("id") and "nextFireAt" in r:
                    timers[str(r["id"])] = {"due": r["nextFireAt"], "prompt": ask.get("prompt", ""), "set": _when(d),
                                            "line": str(ask.get("cron") or r.get("humanSchedule") or ""),
                                            "cron": str(ask.get("cron") or r.get("humanSchedule") or "") if r.get("recurring") else ""}
                elif r.get("id") and any("Cancelled job" in json.dumps(b.get("content")) for b in blocks):
                    timers.pop(str(r["id"]), None)
    except OSError as e:
        if not isinstance(e, FileNotFoundError):
            lost.append(f"its transcript can't be read ({type(e).__name__})")
        return []
    out = []
    for tid, t in timers.items():
        try:
            due = _dt.datetime.fromtimestamp(t["due"] / 1000, _dt.timezone.utc)
        except (TypeError, ValueError, OverflowError, OSError):
            lost.append(f"timer {tid} ({t.get('line') or 'no time'})")
            continue
        if due <= since and t.get("cron"):
            nxt = next_fire(t["cron"], since)
            if nxt is None:
                lost.append(f"timer {tid} ({t['cron']})")
                continue
            if t["set"] and nxt - t["set"] > _dt.timedelta(days=EXPIRE_DAYS):
                continue
            due = nxt
        if due > since:
            out.append({"id": tid, "due": due.astimezone().isoformat(timespec="seconds"), "prompt": str(t["prompt"]),
                        "cron": t.get("line", "")})
    return sorted(out, key=lambda t: _dt.datetime.fromisoformat(t["due"]))
