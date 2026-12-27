"""Home morning digest: one file, `_home/digest.md`, built from what the kit already records per project.

    ak home digest [--since <ISO time | HH:MM>] [--print]   # build it now

For every registered project, newest first, since a cutoff (the last digest, else 18:00 the day before):
board notes (status changes, claims, checkpoints, notes), merges and main-check results (state/events.jsonl),
and alerts (urgent channel posts). Home's own `ak home say` posts get a section of their own. Nothing comes
from a chat's memory. The machine ticker rebuilds it once a day at `[home] digest_hour` (7; -1 = never).
It is only written to the file: sending it anywhere is not this module's job.
"""
from __future__ import annotations

import datetime as _dt
import json
import sys
from pathlib import Path

from agentrykit import capacity as CAP
from agentrykit import registry as R
from agentrykit import util

EVENING_HOUR = 18           # with no digest yet, the cutoff is this hour the day before
MAX_LINES = 12              # per section; the rest is counted
TEXT_MAX = 160


def digest_file() -> Path:
    return CAP.home_state_dir() / "digest.md"


def _state_file() -> Path:
    return CAP.home_state_dir() / "digest.json"


def _when(s) -> _dt.datetime | None:
    """Any time the kit writes (ISO with offset, UTC, or local to the minute) as an aware local time."""
    try:
        t = _dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return t.astimezone()      # a naive time is local (channel posts)


def last_built() -> _dt.datetime | None:
    try:
        return _when(json.loads(_state_file().read_text()).get("at"))
    except (OSError, ValueError, AttributeError):
        return None


def cutoff(now: _dt.datetime) -> _dt.datetime:
    """The last digest, else EVENING_HOUR the day before `now`."""
    last = last_built()
    if last is not None and last < now:
        return last
    return (now - _dt.timedelta(days=1)).replace(hour=EVENING_HOUR, minute=0, second=0, microsecond=0)


def due(now: _dt.datetime, hour: int | None = None) -> bool:
    """The ticker's test: today's `digest_hour` has passed and no digest was built since."""
    hour = R.home_value("digest_hour") if hour is None else hour
    if hour is None or not 0 <= int(hour) <= 23:
        return False
    at = now.replace(hour=int(hour), minute=0, second=0, microsecond=0)
    last = last_built()
    return now >= at and (last is None or last < at)


# ---------------------------------------------------------------- facts: (time, text) pairs

def _short(text) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= TEXT_MAX else text[:TEXT_MAX - 1] + "…"


def board_facts(tickets: list[dict], since: _dt.datetime) -> list[tuple[_dt.datetime, str]]:
    out = []
    for t in tickets:
        for n in t.get("notes") or []:
            at = _when(n.get("at"))
            if at is not None and at >= since:
                out.append((at, _short(f"{t.get('id', '?')} {n.get('text', '')}")))
    return out


def _event_text(e: dict) -> str:
    k = e.get("kind", "")
    sha = str(e.get("sha") or e.get("head") or "")[:9]
    tickets = ", ".join(e.get("tickets") or [])
    if k == "merged":
        return f"merged {tickets or '?'}" + (f" ({sha})" if sha else "")
    if k == "main_check_green":
        return f"main check green at {sha}"
    if k == "main_check_red":
        return f"MAIN CHECK RED at {sha}" + (f" (merged in range: {tickets})" if tickets else "")
    if k == "main_check_timeout":
        return f"main check timed out at {sha} (main unchecked)"
    if k == "main_check_error":
        return f"main check did not run at {sha}: {e.get('error', '')}"
    if k == "main_check_deferred":
        return f"main check deferred at {sha} (main unchecked)"
    if k == "main_red":
        return "main red in a gate" + (f" (tickets {tickets})" if tickets else "")
    if k == "freeze":
        return "merges frozen" + (f": {e['reason']}" if e.get("reason") else "")
    if k == "unfreeze":
        return "merges unfrozen"
    return ""


def event_facts(events: list[dict], since: _dt.datetime) -> list[tuple[_dt.datetime, str]]:
    out = []
    for e in events:
        at = _when(e.get("ts"))
        text = _event_text(e) if at is not None and at >= since else ""
        if text:
            out.append((at, _short(text)))
    return out


def alert_facts(posts: list[dict], since: _dt.datetime) -> list[tuple[_dt.datetime, str]]:
    out = []
    for p in posts:
        at = _when(p.get("at"))
        if p.get("urgent") and at is not None and at >= since:
            out.append((at, _short(f"ALERT from {p.get('from') or '?'}: {p.get('body', '')}")))
    return out


def say_facts(lines: list[dict], since: _dt.datetime) -> list[tuple[_dt.datetime, str]]:
    out = []
    for e in lines:
        at = _when(e.get("at"))
        args = e.get("args") or []
        if e.get("verb") == "say" and at is not None and at >= since and len(args) > 1:
            out.append((at, _short(f"[{e.get('by', '?')}] {args[1]}")))
    return out


# ---------------------------------------------------------------- reading one project (all read-only)

def project_facts(root: Path, since: _dt.datetime) -> list[tuple[_dt.datetime, str]]:
    from agentrykit import board as B
    from agentrykit import channel as CH
    from agentrykit._ccommon import read_events
    cfg = B.kit_config(root)
    facts = []
    try:
        facts += board_facts(B.board_for(root, cfg).all(include_archive=True), since)
    except OSError:
        pass
    facts += event_facts(read_events(root, since.astimezone(_dt.timezone.utc)), since)
    try:
        facts += alert_facts(CH.read(root, urgent=True, limit=200), since)
    except OSError:
        pass
    return facts


def home_say_lines() -> list[dict]:
    f = CAP.home_state_dir() / "logs" / "home-say.jsonl"
    out = []
    try:
        text = f.read_text()
    except OSError:
        return out
    for line in text.splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


# ---------------------------------------------------------------- rendering

def _stamp(at: _dt.datetime, now: _dt.datetime) -> str:
    return at.strftime("%H:%M") if at.date() == now.date() else at.strftime("%d %b %H:%M")


def section(title: str, facts: list[tuple[_dt.datetime, str]], now: _dt.datetime) -> str:
    facts = sorted(facts, key=lambda f: f[0], reverse=True)         # newest first
    lines = [f"## {title}", ""] + [f"- {_stamp(at, now)} {text}" for at, text in facts[:MAX_LINES]]
    if len(facts) > MAX_LINES:
        lines.append(f"- … {len(facts) - MAX_LINES} older")
    return "\n".join(lines) + "\n"


def render(sections: list[tuple[str, list]], quiet: list[str], home_says: list, now: _dt.datetime,
           since: _dt.datetime) -> str:
    out = [f"# Morning digest\n\nBuilt {now.strftime('%Y-%m-%d %H:%M')}, covering since "
           f"{since.strftime('%Y-%m-%d %H:%M')}. Newest first; from the boards, merge and main-check events, "
           f"urgent channel posts and `ak home say`.\n"]
    out += [section(t, f, now) for t, f in sections]
    if home_says:
        out.append(section("Home (ak home say)", home_says, now))
    if quiet:
        out.append(f"Quiet: {', '.join(quiet)}.\n")
    if not sections and not home_says:
        out.append("Nothing was recorded in this window.\n")
    return "\n".join(out)


def build(now: _dt.datetime | None = None, since: _dt.datetime | None = None) -> tuple[Path, str]:
    """Build and write _home/digest.md; record when (the next cutoff). Returns (path, text)."""
    now = now or _dt.datetime.now().astimezone()
    since = since or cutoff(now)
    sections, quiet = [], []
    for p in R.load():
        if p.missing:
            continue
        try:
            facts = project_facts(p.root, since)
        except Exception as e:  # noqa: BLE001 - one broken project must not stop the digest
            facts = [(now, _short(f"could not read this project: {type(e).__name__}: {e}"))]
        if facts:
            sections.append((p.name, facts))
        else:
            quiet.append(p.name)
    says = say_facts(home_say_lines(), since)
    text = render(sections, quiet, says, now, since)
    f = digest_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    util.atomic_write(f, text)
    util.atomic_write(_state_file(), json.dumps({"at": now.isoformat(timespec="seconds"),
                                                 "since": since.isoformat(timespec="seconds")}) + "\n")
    return f, text


# ---------------------------------------------------------------- ak home digest

def parse_since(text: str, now: _dt.datetime) -> _dt.datetime:
    """An ISO time, or HH:MM = the latest such time before now."""
    try:
        h, m = (int(x) for x in text.split(":"))
        t = now.replace(hour=h, minute=m, second=0, microsecond=0)
        return t if t <= now else t - _dt.timedelta(days=1)
    except ValueError:
        pass
    t = _when(text)
    if t is None:
        raise ValueError(f"--since: not a time: {text!r} (an ISO time or HH:MM)")
    return t


def _cmd(a) -> int:
    now = _dt.datetime.now().astimezone()
    try:
        since = parse_since(a.since, now) if a.since else None
        f, text = build(now, since)
    except (ValueError, R.RegistryError, OSError) as e:
        print(f"ak home digest: {e}", file=sys.stderr)
        return 2
    print(text if a.print else f"wrote {f}")
    return 0


def register_home(hsub) -> None:
    from agentrykit import worktime
    worktime.register_home(hsub)
    p = hsub.add_parser("digest", help="build _home/digest.md now: each project's facts since the last digest")
    p.add_argument("--since", metavar="<time>", help="cutoff: an ISO time or HH:MM (default: the last digest, "
                                                     "else 18:00 yesterday)")
    p.add_argument("--print", action="store_true", help="print the digest too")
    p.set_defaults(func=_cmd)
