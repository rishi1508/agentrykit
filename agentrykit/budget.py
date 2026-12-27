"""The daily $ cap: `budget.daily_usd_max` stops new dispatches once today's estimated spend reaches it.

Spend is the same estimate `ak tokens` makes (transcripts x price table) since local midnight. Scanning
transcripts costs a second or two, so the figure is cached in <state>/spend-today.json for a few minutes;
dispatch, `ak do`, the watcher and `ak status` all read it through `spend_today`. The cache also keeps
the split by ticket (`today`), so `ak status`, `ak show`, the board pane and Home can show cost without a scan.
Running chats are not stopped: the cap is a hard stop for NEW chats only. The cap is OFF by default
(DEFAULT_DAILY_USD = 0); set budget.daily_usd_max in Settings to opt in.
"""
from __future__ import annotations

import datetime as _dt
import json
from pathlib import Path

CACHE_SECONDS = 300
OTHERS_SECONDS = 900     # a short-lived program counts for itself only when the ticker has not for this long
DEFAULT_DAILY_USD = 0.0       # no cap; the default budget.daily_usd_max (config.py and _ccommon.py carry the same figure)


def _usd(v) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def daily_cap(cfg: dict) -> float:
    """budget.daily_usd_max (default DEFAULT_DAILY_USD; 0 = no cap). The older budget.daily_usd (alerts
    only) still counts when the new key is unset, which a merged config shows as the default figure."""
    b = cfg.get("budget", {}) or {}
    cap = _usd(b.get("daily_usd_max")) if b.get("daily_usd_max") is not None else None
    old = _usd(b.get("daily_usd")) or 0.0
    if old > 0 and (cap is None or cap == DEFAULT_DAILY_USD):
        return old
    return max(0.0, DEFAULT_DAILY_USD if cap is None else cap)


def _cache(state: Path) -> Path:
    return state / "spend-today.json"


def _read_cache(state: Path, day: str) -> dict | None:
    try:
        c = json.loads(_cache(state).read_text())
        if c.get("day") != day:
            return None
        tickets = c.get("tickets") if isinstance(c.get("tickets"), dict) else {}
        return {"day": day, "at": str(c["at"]), "usd": float(c["usd"]),
                "tickets": {str(k): float(v) for k, v in tickets.items()}}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def cached(state: Path, now: _dt.datetime | None = None) -> dict | None:
    """Today's figures as last worked out, however old, without reading a transcript; None when there are none."""
    now = (now or _dt.datetime.now().astimezone()).astimezone()
    return _read_cache(state, now.strftime("%Y-%m-%d"))


def today(root: Path, cfg: dict, state: Path, now: _dt.datetime | None = None,
          scan=None, max_age: float = CACHE_SECONDS) -> dict | None:
    """{"day", "at", "usd", "tickets": {id: usd}} since local midnight; None = could not tell.
    `usd` is everything; `tickets` holds only what a ticket's chat spent (the rest is the lead, you, unnamed chats)."""
    now = (now or _dt.datetime.now().astimezone()).astimezone()
    day = now.strftime("%Y-%m-%d")
    c = _read_cache(state, day)
    if c:
        try:
            if 0 <= (now - _dt.datetime.fromisoformat(c["at"])).total_seconds() < max_age:
                return c
        except (ValueError, TypeError):
            pass
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    try:
        if scan is None:
            from agentrykit import tokens
            recs = tokens.scan(tokens.transcript_dirs(root, cfg), since=midnight, prices=tokens.price_table(cfg))
        else:
            recs = scan(midnight)
        tickets: dict[str, float] = {}
        for r in recs:
            tid = str(r.get("ticket") or "-")
            if tid != "-":
                tickets[tid] = tickets.get(tid, 0.0) + float(r.get("usd", 0) or 0)
        out = {"day": day, "at": now.isoformat(timespec="seconds"),
               "usd": round(sum(r.get("usd", 0) for r in recs), 4),
               "tickets": {k: round(v, 4) for k, v in tickets.items()}}
    except Exception:  # a parsing problem must never stop dispatch; no figure = no stop
        return None
    try:
        state.mkdir(parents=True, exist_ok=True)
        _cache(state).write_text(json.dumps(out) + "\n")
    except OSError:
        pass
    return out


def spend_today(root: Path, cfg: dict, state: Path, now: _dt.datetime | None = None,
                scan=None, max_age: float = CACHE_SECONDS) -> float | None:
    """Estimated USD spent since local midnight; None = could not tell (no transcripts readable)."""
    d = today(root, cfg, state, now=now, scan=scan, max_age=max_age)
    return None if d is None else d["usd"]


def stop_reason(cap: float, spend: float | None) -> str:
    """Why no new chat may start, or "" when the cap allows it."""
    if cap > 0 and spend is not None and spend >= cap:
        return (f"daily $ cap reached (${spend:.2f} of ${cap:g} today); no new chats until midnight "
                f"(raise budget.daily_usd_max to go on; 0 = no cap)")
    return ""


def cost_text(spend: float | None, cap: float, pace_pct: float = 80) -> str:
    """The one cost line every screen shows: today's estimate against the cap, or that there is no cap."""
    if not cap:   # no cap (the default): just the figure, no cap text
        return f"cost today {'unknown' if spend is None else f'${spend:.2f}'}"
    if spend is None:
        return f"cost today unknown (cap ${cap:g})"
    tail = "STOPPED: no new chats today" if spend >= cap else (
        f"past the {pace_pct:g}% pace target" if spend >= cap * pace_pct / 100 else "ok")
    return f"cost today ${spend:.2f} of ${cap:g} cap: {tail}"


def status_line(root: Path, cfg: dict, state: Path, now: _dt.datetime | None = None, scan=None) -> str:
    """One line for `ak status` and the board pane: always there, cap or no cap."""
    pct = float((cfg.get("budget", {}) or {}).get("pace_target_pct") or 80)
    return cost_text(spend_today(root, cfg, state, now=now, scan=scan), daily_cap(cfg), pct)


def ticket_lines(root: Path, cfg: dict, state: Path, now: _dt.datetime | None = None, scan=None,
                 top: int = 5) -> list[str]:
    """["cost by ticket today: T-2 $3.00 · T-1 $1.75 · other $0.50"], or [] when nothing was spent."""
    d = today(root, cfg, state, now=now, scan=scan)
    if not d or not d["usd"]:
        return []
    rows = sorted(d["tickets"].items(), key=lambda kv: (-kv[1], kv[0]))
    parts = [f"{tid} ${usd:.2f}" for tid, usd in rows[:top]]
    rest = d["usd"] - sum(usd for _, usd in rows[:top])
    if rest >= 0.005:
        parts.append(f"other ${rest:.2f}")
    return ["cost by ticket today: " + " · ".join(parts)]
