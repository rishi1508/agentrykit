"""Background usage reader and the "out of room" notice.

The login the agents run on has its /usage read again every `usage.read_every_min` (default 12) minutes, so dispatch
and the Status tab always work from fresh numbers (5-hour % + reset, week % + reset), even when no Status tab is
open. The read is the Status tab's own reader (`statustab.probe`: Claude Code's /usage screen in a throwaway tmux
session, no model call) into the same shared cache (`_home/usage-cache.json`, a row with its read time `at` and last
try `tried`).

- **One at a time:** at most one read starts per `STAGGER_SEC` on the whole machine (the watcher of every project and
  Home's ticker share one gate).
- **Backoff:** after a failed read (Claude's usage page said "busy"/rate limited, no % on the screen, a 403) the next
  one waits `usage.retry_min` (15) minutes, and never comes before the time the page gave.

`notify_once` tells the top chat once when the login is at or over `usage.all_busy_pct` (80) of its 5-hour window
(fresh readings only), and once when it is back under it and stays there (`usage.room_hold_min`, 5, minutes, or a
window reset passed).
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import threading
import time
from pathlib import Path

from agentrykit._ccommon import cfg_get

READ_EVERY_MIN, RETRY_MIN, STALE_MIN, ALL_BUSY_PCT = 12, 15, 30, 80
ROOM_HOLD_MIN = 5                      # 'room again' waits this long for the drop to hold
STAGGER_SEC = 60                       # machine-wide: at most one read starts per this many seconds
SENDER = "Usage watch"


def _int(cfg: dict, key: str, default: int) -> int:
    v = cfg_get(cfg, key, default)
    return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else default


def every_min(cfg: dict) -> int:
    return _int(cfg, "usage.read_every_min", READ_EVERY_MIN)


def retry_min(cfg: dict) -> int:
    return _int(cfg, "usage.retry_min", RETRY_MIN)


def stale_min(cfg: dict) -> int:
    return _int(cfg, "usage.stale_min", STALE_MIN)


def _x(d: str) -> str:
    return os.path.normpath(os.path.expanduser(str(d))) if d else ""


# ---------------------------------------------------------------- when
def due(row: dict, now: float, every: int = READ_EVERY_MIN, retry: int = RETRY_MIN) -> bool:
    """Pure. Is this cache row due a read? Never read: yes. Last try failed: `retry` min after it (and not before
    the page's own hold time). Last try good: `every` min after the reading. A week that fell too early (`doubt`,
    statustab._week): when the page was not asked for `retry` min. every = 0: never."""
    if every <= 0 or (row.get("hold_until") or 0) > now:
        return False
    tried = row.get("tried") or 0
    if not tried:
        return True
    if row.get("doubt"):
        return now - (row.get("asked") or 0) >= retry * 60
    if row.get("error"):                   # store() keeps "error" only while the last try failed
        return now - tried >= retry * 60
    return now - (row.get("at") or tried) >= every * 60


def read_dirs(cfgs: list[dict]) -> list[str]:
    """The config dirs the projects run on whose usage is worth reading (logins.read_dirs), expanded, in order."""
    from agentrykit import logins
    out: list[str] = []
    for cfg in cfgs:
        for d in logins.get().read_dirs(cfg):
            x = _x(d)
            if x and x not in out:
                out.append(x)
    return out


def pick(accs: list[str], cache: dict, now: float, every: int = READ_EVERY_MIN, retry: int = RETRY_MIN) -> str | None:
    """Pure. The due one with the oldest reading (never read first); None when none is due."""
    rows = {_x(k): v for k, v in cache.items() if isinstance(v, dict)}
    due_now = [a for a in accs if due(rows.get(a) or {}, now, every, retry)]
    return min(due_now, key=lambda a: ((rows.get(a) or {}).get("at") or 0, accs.index(a))) if due_now else None


# ---------------------------------------------------------------- reading
def _gate_path() -> Path:
    from agentrykit import statustab as S
    return S.cache_path().parent / "usagewatch.json"


def take_turn(now: float, gap: float = STAGGER_SEC) -> bool:
    """The machine-wide stagger: True (and the turn is taken) when no read started in the last `gap` seconds."""
    p = _gate_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p.with_suffix(".lock"), "w") as lk:
        try:
            fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        try:
            last = float(json.loads(p.read_text()).get("last_start") or 0)
        except (OSError, ValueError, AttributeError):
            last = 0.0
        if now - last < gap:
            return False
        p.write_text(json.dumps({"last_start": now}))
        return True


def _reader(account: str, cwd: Path) -> dict:
    """The default reader: the Status tab's /usage probe (tests replace this one name)."""
    from agentrykit import statustab as S
    return S.probe(account, cwd)


def _second_reader(account: str, cwd: Path) -> dict:
    """The second reading a doubted week waits for: one quick call, else the /usage screen."""
    from agentrykit import statustab as S
    r = S.ask(account, cwd)
    return _reader(account, cwd) if r.get("error") else r


def read_one(account: str, *, reader=None, every: int = READ_EVERY_MIN, retry: int = RETRY_MIN,
             force: bool = False) -> dict | None:
    """Read one login into the shared cache, under the same lock the Status tab uses (another reader
    busy with it: skip). Re-checks `due` under the lock unless `force`. Returns the reading, or None if skipped."""
    from agentrykit import statustab as S
    path = S.cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha1(account.encode()).hexdigest()[:10]
    with open(path.parent / f"usage-probe-{key}.lock", "w") as lk:
        try:
            fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return None
        row = S.read_cache(path).get(account) or {}
        now = time.time()
        if (row.get("hold_until") or 0) > now or (not force and not due(row, now, every, retry)):
            return None
        try:
            reading = (reader or (_second_reader if row.get("doubt") else _reader))(account, S.probe_dir())
        except Exception as e:  # noqa: BLE001 - a reader bug is stored as a failed read, never raised
            reading = {"error": str(e)[:120]}
        S.store(account, reading, path)
        return reading


_busy = threading.Lock()


def tick(cfgs: list[dict], *, now: float | None = None, reader=None, background: bool = True) -> str | None:
    """One turn of the reader: start the most overdue read (at most one, staggered machine-wide).
    Returns the config dir it started on, or None. In the background (a daemon thread) unless `background` is False."""
    from agentrykit import statustab as S
    now = time.time() if now is None else now
    ev = [e for e in (every_min(c) for c in cfgs) if e > 0]
    if not ev:
        return None
    every, retry = min(ev), max(retry_min(c) for c in cfgs)
    acc = pick(read_dirs(cfgs), S.read_cache(), now, every, retry)
    if acc is None or not _busy.acquire(blocking=False):
        return None
    if not take_turn(now):
        _busy.release()
        return None

    def run() -> None:
        try:
            read_one(acc, reader=reader, every=every, retry=retry)
        finally:
            _busy.release()
    if background:
        threading.Thread(target=run, daemon=True, name="ak-usage-read").start()
    else:
        run()
    return acc


# ---------------------------------------------------------------- out of room
def all_busy(cfg: dict, now: float | None = None, plan: dict | None = None) -> bool | None:
    """True: a fresh reading at or over usage.all_busy_pct of the 5 hours, and none under it. False: a fresh reading
    under it. None: can't tell (nothing read, or stale)."""
    from agentrykit import logins
    now = time.time() if now is None else now
    pct = _int(cfg, "usage.all_busy_pct", ALL_BUSY_PCT)
    p = plan if plan is not None else logins.get().usage(cfg, now)
    lost = {_x(d) for d in logins.get().unusable(cfg)}
    rows = [a for a in p["rows"] if _x(a["dir"]) not in lost]
    fresh = [a for a in rows if a["known"] and (a["age_min"] or 0) <= stale_min(cfg)]
    if any(a["five"] < pct for a in fresh):
        return False
    return True if rows and len(fresh) == len(rows) else None


def _room_held(st: dict, now: float, hold_min: int) -> bool:
    """'room again' only once the drop holds: a 5-hour window reset since it was full, or the
    readings said 'room' for `hold_min` minutes (status lines feed every 30 s, so one odd reading is gone by then).
    Notes the first 'room' in `st`."""
    first = st.setdefault("room_since", now)
    reset = st.get("busy_reset_at")
    return bool(reset and now >= reset) or now - first >= hold_min * 60


def _state(state: Path) -> Path:
    return Path(state) / "usagewatch.json"


def notify_once(root: Path, cfg: dict, state: Path, *, now: float | None = None, post=None,
                plan: dict | None = None) -> list[str]:
    """Tell the top chat once when the 5-hour window is nearly spent, and once when there is room again."""
    import datetime as _dt
    from agentrykit import logins
    if _int(cfg, "usage.all_busy_pct", ALL_BUSY_PCT) <= 0:
        return []
    now = time.time() if now is None else now
    p = plan if plan is not None else logins.get().usage(cfg, now)
    v = all_busy(cfg, now, p)
    try:
        st = json.loads(_state(state).read_text())
    except (OSError, ValueError):
        st = {}
    since = st.get("all_busy_since")
    if v is None or bool(v) == bool(since):
        if v and st.pop("room_since", None) is not None:      # the drop did not hold: nothing to say
            _state(state).write_text(json.dumps(st))
        return []
    if not v and not _room_held(st, now, _int(cfg, "usage.room_hold_min", ROOM_HOLD_MIN)):
        Path(state).mkdir(parents=True, exist_ok=True)
        _state(state).write_text(json.dumps(st))
        return []
    pct = _int(cfg, "usage.all_busy_pct", ALL_BUSY_PCT)
    hm = _dt.datetime.fromtimestamp(now).strftime("%H:%M")

    def when(t):
        return _dt.datetime.fromtimestamp(t).strftime("%H:%M") if t else "?"
    lost = {_x(d) for d in logins.get().unusable(cfg)}
    rows = [a for a in p["rows"] if a["known"] and _x(a["dir"]) not in lost]      # only a usable login
    read = "; ".join(f"{a['dir']} {a['five']:.0f}% (resets {when(a['five_reset_at'])})" for a in rows)
    if v:
        body, line = logins.get().full_says(pct, hm, read)
        st["all_busy_since"] = now
        resets = [a["five_reset_at"] for a in rows if a.get("five_reset_at")]
        st["busy_reset_at"] = min(resets) if resets else None
    else:
        mins = int((now - float(since)) // 60)
        body, line = logins.get().room_says(mins, hm, read)
        for k in ("all_busy_since", "busy_reset_at", "room_since"):
            st.pop(k, None)
    if post is None:
        from agentrykit import roles as R
        from agentrykit import watcher as W
        W.say(root, cfg, body, [R.top_role(cfg)], "Usage watch")
    else:
        post(body)
    Path(state).mkdir(parents=True, exist_ok=True)
    _state(state).write_text(json.dumps(st))
    return [line]
