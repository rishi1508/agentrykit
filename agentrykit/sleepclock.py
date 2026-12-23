"""Ages that leave out the time the machine was asleep (lid closed, suspend).

Without this, a laptop that slept three hours wakes to a page from every watcher ("gate slot stuck 222m",
"8 waiting >30m", "QUEUE-gate idle 328m"). Nothing is stuck: nothing ran while it slept.

The kernel counts the time spent suspended: CLOCK_BOOTTIME - CLOCK_MONOTONIC on Linux (MONOTONIC - UPTIME_RAW on
macOS). Every call here samples it; when it grew since the last sample (any process on this machine, kept in
`<state>/agentrykit/_home/sleep.json`), that is a nap that ended now. `awake(t0, t1)` is t1 - t0 minus the naps
inside it: every stuck/silent/waiting alert ages by it.

a power-off is a nap too ("no merge for 4172 min" must not count 61 h switched off). Each sample keeps
its time (`at`, rewritten at most once a minute); the first sample of a new boot adds the nap from the last
sample of the old boot to the new boot time.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import sys
import time
from pathlib import Path

MIN_NAP_S = 5.0             # less than this is clock noise, not a suspend
KEEP_S = 14 * 86400         # naps older than this are dropped
REBOOT_SLACK_S = 120.0      # boot time moved more than this: a new boot, a fresh baseline
AT_EVERY_S = 60.0           # the last-sample time is rewritten at most this often


def _read_clocks() -> tuple[float, float] | None:
    """(seconds this boot spent suspended, when it booted as unix time); None where the OS cannot tell."""
    try:
        if sys.platform.startswith("linux"):
            with_sleep, without = time.clock_gettime(time.CLOCK_BOOTTIME), time.clock_gettime(time.CLOCK_MONOTONIC)
        elif sys.platform == "darwin":
            with_sleep, without = time.clock_gettime(time.CLOCK_MONOTONIC), time.clock_gettime(time.CLOCK_UPTIME_RAW)
        else:
            return None
    except (AttributeError, OSError):
        return None
    return max(0.0, with_sleep - without), time.time() - with_sleep


def _path() -> Path:
    from agentrykit import util
    return util.xdg_state_home() / util.APP / "_home" / "sleep.json"


@contextlib.contextmanager
def _locked(p: Path):
    p.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(p.with_suffix(".lock"), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def naps(now: float | None = None) -> list[tuple[float, float]]:
    """Sample the clocks and return the known naps as [(start, end)] unix times, oldest first."""
    now = time.time() if now is None else now
    try:
        p = _path()
        with _locked(p):
            try:
                st = json.loads(p.read_text())
            except (OSError, ValueError):
                st = {}
            got = _read_clocks()
            kept = [(float(s), float(e)) for s, e in st.get("naps") or [] if float(e) > now - KEEP_S]
            out, dirty = list(kept), len(kept) != len(st.get("naps") or [])
            if got is not None:
                total, boot_at = got
                if "total" in st and abs(float(st.get("boot_at", 0)) - boot_at) <= REBOOT_SLACK_S:
                    grew = total - float(st["total"])
                    if grew >= MIN_NAP_S:
                        out.append((now - grew, now))
                    dirty = dirty or abs(grew) >= 1
                else:
                    dirty = True            # first sample, or a new boot: this is the baseline
                    last = float(st.get("at") or 0)
                    if "total" in st and last and boot_at - last >= MIN_NAP_S:
                        out.append((last, boot_at))     # switched off from the old boot's last sample
                at = float(st.get("at") or 0)
                if now - at >= AT_EVERY_S or now < at:
                    dirty, at = True, now
                if dirty:
                    tmp = p.with_suffix(f".{os.getpid()}.tmp")
                    tmp.write_text(json.dumps({"boot_at": boot_at, "total": total, "at": at, "naps": out}))
                    os.replace(tmp, p)
            return out
    except OSError:
        return []


def slept(t0: float, t1: float | None = None) -> float:
    """Seconds asleep between unix times t0 and t1 (default now)."""
    t1 = time.time() if t1 is None else t1
    return sum(max(0.0, min(e, t1) - max(s, t0)) for s, e in naps())


def awake(t0: float, t1: float | None = None) -> float:
    """t1 - t0 (t1 default now) without the time the machine slept in between."""
    t1 = time.time() if t1 is None else t1
    return t1 - t0 - slept(t0, t1)
