"""Where each project's time went, per day: `ak home times`, and one line per project with the morning digest.

- built: the time its chats worked (a chat's replies, breaks over GAP_SEC left out), all chats added up
- tests / waiting for a slot: every turn in the machine's test queue (`_home/test-times.jsonl`, written by
  slots.machine_gate), plus test runs in the cloud and the runs that still wait
- waiting for a person: while at least one question to the owner was open (needs.json)
- red until repaired: from a red gate to that ticket's merge, from a red main check to the merge of its repair ticket
- waiting for the night check: from that merge to the next check of main; red again, the red goes on from there"""
from __future__ import annotations

import datetime as _dt
import json
import sys
import time
from pathlib import Path

GAP_SEC = 300
KEEP_DAYS = 60
QUICK_SEC = 60


def _home() -> Path:
    from agentrykit import util
    d = util.xdg_state_home() / util.APP / "_home"
    d.mkdir(parents=True, exist_ok=True)
    return d


def times_file() -> Path:
    return _home() / "test-times.jsonl"


def note(**row) -> None:
    """One turn in the test queue. Never raises: the run matters, its record does not."""
    try:
        with times_file().open("a") as fh:
            fh.write(json.dumps({"at": round(time.time()), **row}) + "\n")
    except OSError:
        pass


def rows(since: float = 0) -> list[dict]:
    out = []
    try:
        lines = times_file().read_text().splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            r = json.loads(line)
            if float(r["at"]) >= since:
                out.append(r)
        except (ValueError, KeyError, TypeError):
            continue
    return out


def prune() -> None:
    keep = rows(time.time() - KEEP_DAYS * 86400)
    from agentrykit import util
    if times_file().exists():
        util.atomic_write(times_file(), "".join(json.dumps(r) + "\n" for r in keep))


def _ts(s) -> float:
    try:
        return _dt.datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _union(spans: list[tuple[float, float]], a: float, b: float) -> float:
    """Seconds of [a, b] covered by at least one span."""
    total, end = 0.0, a
    for s, e in sorted((max(s, a), min(e, b)) for s, e in spans if s < b):
        if e > end:
            total += e - max(s, end)
            end = e
    return total


def _built(stamps: list[tuple[str, float]]) -> float:
    last, total = {}, 0.0
    for chat, t in sorted(stamps, key=lambda x: x[1]):
        if chat in last and t - last[chat] <= GAP_SEC:
            total += t - last[chat]
        last[chat] = t
    return total


def _red(events: list[dict], end: float) -> tuple[list[tuple[float, float]], list[tuple[float, float]]]:
    """(red until repaired, repaired but not yet proven by a check of main)."""
    spans, proof, since, main, fix, merged = [], [], {}, 0.0, "", 0.0
    for e in events:
        t, kind = _ts(e.get("ts")), e.get("kind")
        if kind in ("gate_failed", "gate_timeout"):
            for x in e.get("tickets") or ():
                since.setdefault(x, t)
        elif kind == "merged":
            spans += [(since.pop(x), t) for x in e.get("tickets") or () if x in since]
            if main and fix in (e.get("tickets") or ()):
                spans.append((main, t))
                main, merged = 0.0, t
        elif kind == "main_check_ticket":
            fix = e.get("ticket") or ""
        elif kind in ("main_check_red", "main_check_green"):
            if merged:
                proof.append((merged, t))
                merged = 0.0
            if kind == "main_check_red":
                main = main or t
            elif main:
                spans.append((main, t))
                main = 0.0
    # a ticket's red nobody merged within a day was dropped, not repaired
    return (spans + [(s, min(end, s + 86400)) for s in since.values()] + ([(main, end)] if main else []),
            proof + ([(merged, end)] if merged else []))


def day(root: Path, name: str, cfg: dict, date: _dt.date) -> dict:
    """{built, tests, slot, person, red, proof}: seconds of `date` (local midnight to midnight, or now); `quick`: how many
    runs took a minute or less, and how long those waited."""
    from agentrykit import tokens
    from agentrykit._ccommon import read_events
    start = _dt.datetime.combine(date, _dt.time()).astimezone()
    a, b = start.timestamp(), min((start + _dt.timedelta(days=1)).timestamp(), time.time())
    recs = tokens.scan(tokens.transcript_dirs(root, cfg), since=start.astimezone(_dt.timezone.utc))
    stamps = [(f"{r['session']}{r['subagent']}", _ts(r["ts"])) for r in recs]
    turns = [r for r in rows(a) if r.get("project") == name and r["at"] < b]
    # a week back, so a red that began earlier is seen; one older than that was given up
    events = [e for e in read_events(root, start.astimezone(_dt.timezone.utc) - _dt.timedelta(days=7))
              if _ts(e.get("ts")) < b]
    cloud = sum(float(e.get("secs") or 0) for e in events if e.get("kind") == "cloud_run" and _ts(e["ts"]) >= a)
    try:
        needs = json.loads((_home() / "needs.json").read_text()).get("needs") or []
    except (OSError, ValueError, AttributeError):
        needs = []
    needs = needs.values() if isinstance(needs, dict) else needs
    waits = [(_ts(n.get("at")), _ts(n.get("closed_at")) or b) for n in needs
             if n.get("project") == name and n.get("who") == "you" and n.get("at")]
    from agentrykit import slots                    # those still waiting now count too; on a past day there are none
    queue = slots._machine_waiters(slots.machine_dir()) if b >= time.time() - 60 else []
    still = sum(max(0.0, b - max(float(w["ts"]), a)) for w in queue if w.get("project") == name)
    quick = [float(r.get("wait") or 0) for r in turns if 0 < float(r.get("secs") or 0) <= QUICK_SEC]
    red, proof = _red(events, b)
    return {"quick": [len(quick), sum(quick)], "built": _built([s for s in stamps if a <= s[1] < b]),
            "tests": sum(float(r.get("secs") or 0) for r in turns) + cloud,
            "slot": sum(float(r.get("wait") or 0) for r in turns) + still,
            "person": _union(waits, a, b), "red": _union(red, a, b), "proof": _union(proof, a, b)}


def line(name: str, d: dict) -> str:
    h = lambda k: f"{d[k] / 3600:.1f} h"  # noqa: E731
    return (f"{name}: built {h('built')}, tests {h('tests')}, waited for a test slot {h('slot')} "
            f"(of it {d['quick'][1] / 3600:.1f} h before {d['quick'][0]} runs of a minute or less), "
            f"waited for a person {h('person')}, red until repaired {h('red')}"
            + (f", repaired and waiting for the night check {h('proof')}" if d["proof"] >= 180 else ""))


def report(date: _dt.date) -> list[str]:
    """One line per project that worked or tested for a quarter of an hour or more on `date`."""
    from agentrykit import board as B
    from agentrykit import registry as R
    out = []
    for p in R.load():
        if p.missing:
            continue
        try:
            d = day(p.root, p.name, B.kit_config(p.root), date)
        except Exception as e:  # noqa: BLE001 - one broken project must not hide the others
            out.append(f"{p.name}: could not be read ({type(e).__name__}: {e})"[:200])
            continue
        if max(d["built"], d["tests"], d["slot"]) >= 900:
            out.append(line(p.name, d))
    return out


def _cmd(a) -> int:
    try:
        date = _dt.date.fromisoformat(a.day) if a.day else _dt.date.today() - _dt.timedelta(days=1)
    except ValueError:
        print("ak home times: give the day as YYYY-MM-DD", file=sys.stderr)
        return 2
    print("\n".join(report(date)) or f"nothing was worked on {date}")
    return 0


def register_home(hsub) -> None:
    p = hsub.add_parser("times", help="where each project's time went on a day: built, tests, waiting, red")
    p.add_argument("day", nargs="?", default="", metavar="YYYY-MM-DD", help="default: yesterday")
    p.set_defaults(func=_cmd)
