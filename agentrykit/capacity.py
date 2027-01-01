"""Capacity: one machine budget, allotted to projects by priority.

`allot()` is pure (no I/O): projects' demand + the login's usage windows + the [home] table -> worker
slots per project. The machine ticker writes its result to `_home/allot.json`; `dispatch.decide`
reads it through `read_allot()` (fresh = under 5 min old) and caps that project's `max_chats` with it.

`usage()` is the usage-source chain for the current login, first that answers wins:
plugin `usage` hook -> `capacity.usage_command` -> token estimate (`capacity.window_tokens`) ->
the Status tab's /usage readings of the login new chats run on -> None (unknown). A login marked limited (`ak dispatch --mark-limited`) reads as used = 100 %.
"""
from __future__ import annotations

import datetime as _dt
import json
import math
import shlex
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path

from agentrykit import util
from agentrykit._ccommon import cfg_get

WEIGHTS = {"first": 1000, "high": 3, "normal": 2, "low": 1}    # first: served before all others
DEFAULT_TARGET = 85
ALLOT_MAX_AGE = _dt.timedelta(minutes=5)
WINDOW_HOURS = {"5h": 5.0, "7d": 168.0}
ROTATE_MIN = 30                # equal projects swap who gets the odd slot this often
USAGE_COMMAND_TIMEOUT = 10.0


@dataclass(frozen=True)
class Demand:
    id: str
    priority: str = "normal"       # first | high | normal | low
    queued: int = 0
    running: int = 0
    paused: bool = False
    own_max_chats: int = 16
    urgent: bool = False          # a P0 or P1 ticket is among the queued ones


@dataclass(frozen=True)
class Window:
    name: str
    used_pct: float
    resets_at: str = ""            # iso; "" = unknown (no projection)
    burn_pct_per_h: float = 0.0


@dataclass(frozen=True)
class Usage:
    windows: tuple[Window, ...] = field(default_factory=tuple)
    source: str = ""
    readings: tuple[dict, ...] = ()   # what was read, with resets and pace (login_usage only)

    def to_json(self) -> dict:
        from agentrykit import logins
        return {"windows": [asdict(w) for w in self.windows], "source": self.source,
                logins.get().readings_key: list(self.readings)}


def usage_from_json(data) -> Usage | None:
    """{"windows": [{name, used_pct, resets_at?, burn_pct_per_h?}]} -> Usage; anything malformed -> None."""
    try:
        ws = tuple(Window(str(w["name"]), float(w["used_pct"]), str(w.get("resets_at") or ""),
                          float(w.get("burn_pct_per_h") or 0)) for w in data["windows"])
    except (KeyError, TypeError, ValueError):
        return None
    return Usage(ws, str(data.get("source") or ""))


# ---------------------------------------------------------------- pure allotment
def _parse(ts: str) -> _dt.datetime | None:
    try:
        t = _dt.datetime.fromisoformat(ts)
    except (TypeError, ValueError):
        return None
    return t if t.tzinfo else t.astimezone()


FIVE_HOUR_NAMES = ("five_hour", "5h")
WEEKLY_NAMES = ("week", "7d", "seven_day")     # login_usage writes "week"; a usage.command may say "7d"


def weekly_off(home: dict) -> bool:
    """[home] weekly_cap = 0: the weekly projection no longer caps slots."""
    return str(home.get("weekly_cap", 1)).strip() in ("0", "off", "false", "False")


def weekly_stop(home: dict) -> float:
    return float(home.get("weekly_stop_pct", 98))


def weekly_stopped(usage: Usage | None, home: dict) -> Window | None:
    """The weekly window when weekly_cap is 0 and it has reached weekly_stop_pct (None = not stopped)."""
    if usage is None or not weekly_off(home):
        return None
    return next((w for w in usage.windows if w.name in WEEKLY_NAMES and w.used_pct >= weekly_stop(home)), None)


def machine_slots(usage: Usage | None, home: dict, now: _dt.datetime, cost: float | None = None) -> int:
    """home.max_chats, cut so every window ends near pace_target_pct. The tightest window wins.
    `cost` = % of the 5-hour window one running chat uses per hour (chat_cost): with it the slots are the number of
    chats that reach the target just at the reset; without it the average pace is scaled down from the cap."""
    from agentrykit import registry as R
    cap = int(home.get("max_chats") or R.HOME_FIELDS["max_chats"][1])   # one default, the one settings shows
    target = float(home.get("pace_target_pct", DEFAULT_TARGET))
    if usage is None:
        return cap
    s = cap
    for w in usage.windows:
        used = w.used_pct
        if w.name in WEEKLY_NAMES and weekly_off(home):     # the owner lets the week run out
            if used >= weekly_stop(home):
                return 0
            continue
        if used >= target:
            return 0
        reset = _parse(w.resets_at)
        hours = max(0.0, (reset - now).total_seconds() / 3600) if reset else 0.0
        proj = used + max(0.0, w.burn_pct_per_h) * hours
        n = cap
        if cost and w.name in FIVE_HOUR_NAMES and hours:
            n = min(cap, round((target - used) / (cost * hours)))
            if used < target - 5:
                n = max(n, 1)
        elif proj > target:
            n = math.floor(cap * (target - used) / (proj - used))
            if used < target - 5:
                n = max(n, 1)
        s = min(s, n)
    return s


def allot(projects: list[Demand], usage: Usage | None, home: dict, now: _dt.datetime,
          cost: float | None = None) -> dict[str, int]:
    """Worker slots per project id. Running workers count against their share; a share below
    `running` only blocks new starts. Deterministic for a given `now`. Ties rotate: every ROTATE_MIN
    minutes the next project (by id) is first in line for the odd slots, so equal projects all get a turn."""
    out = {p.id: 0 for p in projects}
    want = {p.id: 0 if p.paused else max(0, min(p.queued + p.running, p.own_max_chats)) for p in projects}
    weight = {p.id: WEIGHTS.get(p.priority, WEIGHTS["normal"]) for p in projects}
    left = cap = machine_slots(usage, home, now, cost)
    ids = sorted(out)
    turn = int(now.timestamp() // (ROTATE_MIN * 60))
    rank = {i: (n - turn) % len(ids) for n, i in enumerate(ids)}
    active = sorted(i for i, n in want.items() if n > 0)
    while active and left > 0:
        total = sum(weight[i] for i in active)
        exact = {i: left * weight[i] / total for i in active}
        share = {i: math.floor(x) for i, x in exact.items()}
        spare = left - sum(share.values())
        for i in sorted(active, key=lambda i: (-(exact[i] - share[i]), rank[i]))[:spare]:
            share[i] += 1
        full = [i for i in active if share[i] >= want[i]]
        if not full:
            out.update(share)
            break
        for i in full:          # satisfied: take only what it wants, the rest flows on
            out[i] = want[i]
            left -= want[i]
        active = [i for i in active if i not in full]
    # a share below `running` stops nothing, so the rotation could start chats on top of ones still running
    # elsewhere (cap 4 -> 8 running). New starts fit in what the running chats leave of the machine cap.
    running = {p.id: p.running for p in projects}
    room = max(0, cap - sum(running.values()))
    new = {i: max(0, out[i] - running[i]) for i in out}
    for i in sorted(out, key=lambda i: (weight[i], -rank[i])):    # the lowest priority, last in line, gives first
        cut = min(new[i], max(0, sum(new.values()) - room))
        new[i] -= cut
        out[i] -= cut
    # paced below what already runs, a project without a chat would wait for hours: its P0 or P1 gets one
    free = int(home.get("max_chats") or cap) - sum(running.values()) - sum(new.values()) if cap else 0
    for p in sorted(projects, key=lambda p: (-weight[p.id], rank[p.id])):
        if free > 0 and p.urgent and want[p.id] and not running[p.id] and not out[p.id]:
            out[p.id] = 1
            free -= 1
    return out


# ---------------------------------------------------------------- what a chat costs
COST_SPAN = 3600               # measured over the last hour,
COST_MIN_SEC = 20 * 60         # from 20 minutes on,
COST_MIN_CHAT_H = 1.0          # with at least one chat-hour in them
COST_FLOOR = 2.0               # open chats that mostly wait look cheap; the next window must not start with a crowd
COST_UNTIL = DEFAULT_TARGET    # from here on chats save and wait


def five_hour(usage: Usage | None) -> Window | None:
    return next((w for w in usage.windows if w.name in FIVE_HOUR_NAMES), None) if usage else None


def window_over(mark: str, usage: Usage | None, now: _dt.datetime) -> bool:
    """Does this reading show that the 5-hour window which ends at `mark` is over? Only a fresh reading counts: a later
    reset time (10 minutes apart: the same window is not always reported to the second), or none once `mark` has passed."""
    w, end = five_hour(usage), _parse(mark)
    if usage is None or end is None:
        return False
    new = _parse(w.resets_at) if w else None        # no window: nobody has used the new one yet
    return now >= end if new is None else new - end > _dt.timedelta(minutes=10)


def chat_cost(usage: Usage | None, running: int, now: _dt.datetime, path: Path | None = None) -> float | None:
    """% of the 5-hour window one running worker chat uses per hour, measured from the last hour's readings and kept
    for the start of the next window. None = never measured. Main chats' use is in it: it has to fit in too.
    Readings from the target on are left out: chats that save or wait for the reset would look cheap."""
    p = path or home_state_dir() / "chat-cost.json"
    try:
        d = json.loads(p.read_text())
        cost, rows = d.get("cost"), list(d.get("rows") or [])
    except (OSError, ValueError, AttributeError):
        d, cost, rows = {}, None, []
    w = five_hour(usage)
    if w is None:
        return cost
    t, key = now.timestamp(), f"{usage.source} {w.resets_at[:15]}"
    if d.get("window") != key or (rows and (w.used_pct < rows[-1][1] or t - rows[-1][0] > 900)) or w.used_pct >= COST_UNTIL:
        rows = []                          # another window or login, or the ticker stood still
    if w.used_pct < COST_UNTIL and (not rows or t - rows[-1][0] >= 60):
        rows.append([round(t), w.used_pct, running])
    elif d.get("window") == key and rows:
        return cost
    rows = [r for r in rows if t - r[0] <= COST_SPAN]
    chat_h = sum(a[2] * (b[0] - a[0]) for a, b in zip(rows, rows[1:])) / 3600
    if rows and rows[-1][0] - rows[0][0] >= COST_MIN_SEC and chat_h >= COST_MIN_CHAT_H:
        cost = round(max(COST_FLOOR, (rows[-1][1] - rows[0][1]) / chat_h), 2)
    p.parent.mkdir(parents=True, exist_ok=True)
    util.atomic_write(p, json.dumps({"window": key, "cost": cost, "rows": rows}) + "\n")
    return cost


# ---------------------------------------------------------------- allot.json
def home_state_dir() -> Path:
    return util.xdg_state_home() / util.APP / "_home"


def allot_path() -> Path:
    return home_state_dir() / "allot.json"


def write_allot(slots: dict[str, int], usage: Usage | None, now: _dt.datetime, path: Path | None = None) -> Path:
    data = {"at": now.isoformat(timespec="seconds"), "usage": usage.to_json() if usage else None, "slots": slots}
    p = path or allot_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    return util.atomic_write(p, json.dumps(data, indent=1) + "\n")


def read_allot(project_id: str, now: _dt.datetime, path: Path | None = None) -> int | None:
    """This project's slots from a fresh allot.json (< 5 min old); None = no file, stale, or not listed."""
    p = path or allot_path()
    try:
        data = json.loads(p.read_text())
        at = _parse(data["at"])
        n = data["slots"][project_id]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if at is None or not isinstance(n, int) or not (_dt.timedelta(0) <= now - at < ALLOT_MAX_AGE):
        return None
    return max(0, n)


# ---------------------------------------------------------------- usage-source chain
def _from_command(cmd: str) -> Usage | None:
    try:
        r = subprocess.run(shlex.split(cmd), capture_output=True, text=True, timeout=USAGE_COMMAND_TIMEOUT)
        return usage_from_json(json.loads(r.stdout)) if r.returncode == 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def estimate(records: list[dict], window_tokens: dict, now: _dt.datetime) -> Usage | None:
    """Tokens spent in each window (records from tokens.scan) ÷ the user's window size. Unset sizes skip."""
    ws = []
    for name, hours in WINDOW_HOURS.items():
        size = window_tokens.get(name)
        if not isinstance(size, (int, float)) or isinstance(size, bool) or size <= 0:
            continue
        start, last_hour = now - _dt.timedelta(hours=hours), now - _dt.timedelta(hours=1)
        spent = recent = 0
        first = None
        for r in records:
            t = _parse(r.get("ts", ""))
            if t is None or t < start or t > now:
                continue
            n = int(r.get("input", 0)) + int(r.get("output", 0)) + int(r.get("cache_w", 0))
            spent += n
            recent += n if t >= last_hour else 0
            first = t if first is None or t < first else first
        reset = (first + _dt.timedelta(hours=hours)).isoformat() if first else ""
        ws.append(Window(name, 100.0 * spent / size, reset, 100.0 * recent / size))
    return Usage(tuple(ws), "estimate") if ws else None


def _limited_window(cfg: dict, limited: dict[str, str], now: _dt.datetime) -> Window | None:
    """The configured login (or, with none configured, the current one) is limited -> used = 100."""
    from agentrykit import account as A
    dirs = A.configured(cfg)
    keys = dirs or list(limited)
    untils = [_parse(limited.get(k, "")) for k in keys]
    if not keys or any(u is None or u <= now for u in untils):
        return None
    return Window("limited", 100.0, max(untils).isoformat(), 0.0)


def usage(root: Path, cfg: dict, now: _dt.datetime, limited: dict[str, str] | None = None,
          scan=None) -> Usage | None:
    """Where the usage comes from, first answer wins. `scan(dirs, since)` defaults to tokens.scan (injectable for tests)."""
    lim = _limited_window(cfg, limited or {}, now)
    if lim is not None:
        return Usage((lim,), "limited")
    from agentrykit import plugin_api as PA
    u = PA.usage_hook(root, now)
    if u is not None:
        return u
    cmd = str(cfg_get(cfg, "capacity.usage_command", "") or "").strip()
    from agentrykit import trust
    if cmd and trust.allowed(root, cfg, "capacity.usage_command") and (u := _from_command(cmd)) is not None:
        return Usage(u.windows, u.source or "command")
    wt = cfg_get(cfg, "capacity.window_tokens", {}) or {}
    if any(isinstance(v, (int, float)) and v > 0 for v in wt.values()):
        from agentrykit import tokens as T
        scan = scan or T.scan
        since = now - _dt.timedelta(hours=max(WINDOW_HOURS.get(k, 0) for k in wt))
        return estimate(scan([a / "projects" for a in T.account_dirs(cfg)], since), wt, now)
    return login_usage(cfg, now)


LOGIN_WINDOW_H = {"five": 5.0, "week": 168.0}


def _burn(used: float, reset_at: float | None, read_at: float, hours: float) -> float:
    """The window's average pace so far, % per hour: used at the reading ÷ the hours its window had run then.
    0 with no reset known, or under 15 min into the window (too short to be a pace)."""
    if not reset_at:
        return 0.0
    ran = hours - (reset_at - read_at) / 3600
    return round(used / ran, 2) if 0.25 <= ran <= hours else 0.0


def login_usage(cfg: dict, now: _dt.datetime) -> Usage | None:
    """The Status tab's own /usage readings, for the login new chats run on: its 5-hour and weekly windows, each with its reset and average
    pace. `readings` holds the rows it came from. None = nothing read yet.
    A login read long ago never stands in for one read just now, and a window that has reset since an old reading is
    unknown (None, left out of `windows`), not 0 (a login last read two days before showed and paced as 0 %)."""
    try:
        from agentrykit import logins
        rows = [a for a in logins.get().usage(cfg, now.timestamp())["rows"] if a["known"]]
    except Exception:  # noqa: BLE001 - no readings = unknown, as before
        return None
    if not rows:
        return None
    a = logins.get().new_chat_row([r for r in rows if not r["stale"]] or rows)
    iso = lambda t: _dt.datetime.fromtimestamp(t).astimezone().isoformat() if t else ""   # noqa: E731

    def win(r: dict, k: str) -> tuple[float | None, str, float]:
        read_at = now.timestamp() - 60 * (r["age_min"] or 0)
        end = r[f"{k}_reset_at"]
        if r["stale"] and (not end or end - read_at > LOGIN_WINDOW_H[k] * 3600 + 60):   # that window is over
            return None, iso(end), 0.0
        return r[k], iso(r[f"{k}_reset_at"]), _burn(r[k], r[f"{k}_reset_at"], read_at, LOGIN_WINDOW_H[k])

    readings = []
    for r in rows:
        (f, fr, fb), (w, wr, wb) = win(r, "five"), win(r, "week")
        readings.append({"dir": r["dir"], "five_hour_pct": f, "five_hour_resets_at": fr, "five_hour_burn_pct_per_h": fb,
                      "week_pct": w, "week_resets_at": wr, "week_burn_pct_per_h": wb, "read_min_ago": r["age_min"],
                      "room": r["room"], "stale": r["stale"]})   # older than usage.stale_min
    ws = tuple(Window(n, *w) for n, w in (("five_hour", win(a, "five")), ("week", win(a, "week"))) if w[0] is not None)
    return Usage(ws, f"status tab ({a['dir']})", tuple(readings)) if ws else None
