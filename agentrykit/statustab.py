"""The cockpit's Status tab (window `status`, Alt+2): how much Claude is left, what runs, what the machine has.

    ak statustab [--home] [--once]   # the live tab; --home = every project (the Home session); --once = print and exit

Sections: how much Claude is left (5 hours + week with 'resets in'), WHO IS WORKING, CONNECTORS (the claude.ai
connectors each chat loaded), NEEDS YOU, TASKS, RELEASE, GITHUB RUNNER, then MACHINE and GATE QUEUE, and HEADS-UP when
something is wrong. ↓ / PgDn scroll a page taller than the pane. Usage is read from Claude Code's own /usage screen in
a throwaway tmux session (no model call, $0; no login file is read). `r` redraws at once from the cache and re-reads
with a progress bar; the tab re-reads by itself every 10 minutes. The cache (`_home/usage-cache.json`) is shared by
every project's tab and Home, so one reading serves them all.
"""
from __future__ import annotations

import datetime as _dt
import fcntl
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

from agentrykit import term

LOOK_SEC = 3                   # a tab nobody sees draws nothing; it looks this often whether it is shown now
REDRAW_SEC = 15                # the tab recomputes and redraws at most this often (keys redraw at once)
NICE = 10                      # the tab runs at this nice value, so gates and chats get the CPU first
REFRESH_EVERY = 600            # seconds between automatic re-reads (machine-wide, every reader)
FORCE_GAP = 120                # r re-reads only if the last try is older than this
PROBE_TIMEOUT = 30.0           # one whole read, start to parse
BAR_W = 30
_FIRST_RUN = re.compile(r"Press Enter to continue|Select login method|Choose the text style")
# Claude Code's /usage panel refuses when it is asked too often ("✘ The usage page is rate limited until
# 11:41am"), and a login that may not use Claude answers 403 / "disabled ... subscription access".
_BUSY = re.compile(r"rate limited until\s+((?:[A-Z][a-z]{2} \d{1,2},? )?\d{1,2}(?::\d{2})?\s*[ap]m)", re.I)
_REFUSED = re.compile(r"disabled (?:Claude )?subscription access|API Error: 403|\b403\b.*(?:forbidden|permission)"
                      r"|Please run /login|token has expired", re.I)
BUSY_HOLD = 600                # a busy screen without a readable time: wait this long

# ---------------------------------------------------------------- reading /usage
def screen_refusal(screen: str, now: float | None = None) -> dict | None:
    """A /usage screen that refuses -> {"error", "kind": "busy" | logins.refused[0], "hold_until"?}; None otherwise."""
    now = time.time() if now is None else now
    m = _BUSY.search(screen)
    if m:
        t = reset_at(re.sub(r"\s+(?=[ap]m$)", "", m.group(1).strip()), now)
        t = t if t and t - now < 6 * 3600 else now + BUSY_HOLD
        return {"error": f"Claude's usage page is busy, next read at {_dt.datetime.fromtimestamp(t):%H:%M}",
                "kind": "busy", "hold_until": t}
    if _REFUSED.search(screen):
        from agentrykit import logins
        kind, says = logins.get().refused
        return {"error": says, "kind": kind}
    return None


def parse_usage(screen: str) -> dict | None:
    """The /usage screen -> {five, five_reset, week, week_reset}; None when neither window is on it."""
    out: dict = {}
    mode = ""
    for line in screen.splitlines():
        if "Current session" in line:
            mode = "five"
            continue
        if "Current week (all" in line:
            mode = "week"
            continue
        if not mode:
            continue
        m = re.search(r"(\d+)% used", line)
        if m:
            out[mode] = int(m.group(1))
            continue
        if "Resets" in line:
            out[f"{mode}_reset"] = re.sub(r"\s*\(.*\)\s*$", "", line.split("Resets", 1)[1]).strip()
            mode = ""
    return out if ("five" in out or "week" in out) else None


_PLAIN = re.compile(r"^Current (session|week \(all models\)): (\d+)% used(?:.*?\bresets ([^(\n]+))?", re.M)


def ask(account: str, cwd: Path, run=subprocess.run) -> dict:
    """The /usage page as text, in one call (`claude -p /usage`; no model answers it). {"error"} when it gives no week."""
    try:
        text = run([*_claude_argv(account), "-p", "/usage", "--no-session-persistence"], cwd=cwd, stdin=subprocess.DEVNULL,
                   capture_output=True, text=True, timeout=120).stdout
    except (OSError, subprocess.SubprocessError) as e:
        return {"error": str(e)[:120]}
    out: dict = {}
    for name, pct, back in _PLAIN.findall(text):
        k = "five" if name == "session" else "week"
        out[k] = int(pct)
        if back:
            out[f"{k}_reset"] = back.strip()
    return out if "week" in out else {"error": "claude -p /usage gave no week"}


def default_account() -> str:
    return os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude")


def _claude_argv(account: str) -> list[str]:
    """`claude` on that config dir. The default one (~/.claude) runs WITHOUT CLAUDE_CONFIG_DIR: with it set,
    Claude Code reads ~/.claude/.claude.json (never set up, so a welcome screen) instead of ~/.claude.json."""
    acc = str(Path(account).expanduser())
    env = ["env", "-u", "CLAUDE_CONFIG_DIR"]
    if acc != str(Path.home() / ".claude"):
        env.append(f"CLAUDE_CONFIG_DIR={acc}")
    return env + ["claude", "--model", "haiku"]


def probe(account: str, cwd: Path, timeout: float = PROBE_TIMEOUT, tmux=None, clock=time.monotonic,
          nap=time.sleep, trust: bool = True) -> dict:
    """Read the /usage screen of one config dir's login. Returns the parsed reading, or {"error": "..."}; never raises."""
    if tmux is None:
        if not shutil.which("tmux") or not shutil.which("claude"):
            return {"error": "needs tmux and claude on PATH"}
        tmux = lambda *a: subprocess.run(["tmux", "-u", *a], capture_output=True, text=True,   # noqa: E731
                                         encoding="utf-8", errors="replace").stdout
    if trust:
        acc = str(Path(account).expanduser())
        env = {} if acc == str(Path.home() / ".claude") else {"CLAUDE_CONFIG_DIR": acc}
        from agentrykit import launch as L
        L.pretrust(cwd, env)                  # else Claude Code opens on "do you trust this folder?"
    s = f"ak-usage-{os.getpid()}-{secrets.token_hex(3)}"
    end = clock() + timeout
    tmux("new-session", "-d", "-s", s, "-x", "140", "-y", "60", "-c", str(cwd), *_claude_argv(account))
    try:
        screen = ""
        while clock() < end:                  # wait for the input box (startup time varies with hooks and MCP)
            nap(0.4)
            screen = tmux("capture-pane", "-p", "-t", f"={s}:")
            if "trust this folder" in screen or _FIRST_RUN.search(screen) or "❯" in screen or screen_refusal(screen):
                break
        if "trust this folder" in screen:
            return {"error": "Claude Code asks whether to trust its folder"}
        if _FIRST_RUN.search(screen):
            return {"error": "Claude Code stopped at a first-run or sign-in screen"}
        if screen_refusal(screen):
            return screen_refusal(screen)
        if "❯" not in screen:
            return {"error": f"Claude Code didn't open within {int(timeout)} s"}
        tmux("send-keys", "-t", f"={s}:", "/usage")
        nap(0.5)
        tmux("send-keys", "-t", f"={s}:", "Enter")
        got = None
        while clock() < end:                  # the panel scrolls in its own box: push the week's reset into view
            nap(0.5)
            screen = tmux("capture-pane", "-p", "-t", f"={s}:")
            no = screen_refusal(screen)       # say why at once, never wait out the timeout
            if no:
                return no
            got = parse_usage(screen)
            if got and "week_reset" in got:
                break
            tmux("send-keys", "-t", f"={s}:", "Down", "Down", "Down")
        if got:
            return got
        last = next((ln.strip() for ln in reversed(screen.splitlines()) if ln.strip() and "❯" not in ln), "")
        return {"error": f"the /usage panel showed no numbers within {int(timeout)} s"
                         + (f" (last line: {last[:60]})" if last else "")}
    finally:
        tmux("kill-session", "-t", f"={s}")


# ---------------------------------------------------------------- the shared cache
def cache_path() -> Path:
    from agentrykit import capacity
    return capacity.home_state_dir() / "usage-cache.json"


def probe_dir() -> Path:
    """Where the probe's throwaway chat opens: a folder of its own (never a project, so no project hooks run)."""
    d = cache_path().parent / "usage-probe"
    d.mkdir(parents=True, exist_ok=True)
    return d


def read_cache(path: Path | None = None) -> dict:
    try:
        d = json.loads((path or cache_path()).read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


SAME_WINDOW_SEC = 3600   # two resets this close are the same window (the /usage screen gives minutes, the feed seconds)


def _window_max(old: dict, new: dict, t: float) -> dict:
    """Use only grows within a window, so a lower % for the same, not yet passed reset is an older reading (an
    idle chat's status line, or a /usage probe) and the cached % stays: else the usage watch says 'busy' and
    'room again' a minute apart."""
    out = dict(new)
    for k in ("five",):                      # the week: _week
        a, b = old.get(k), new.get(k)
        ra = reset_at(old.get(k + "_reset"), float(old.get("at") or t))
        if isinstance(a, (int, float)) and b is None and ra is not None and ra > t:     # not in this reading: no news
            out.update({k: a, k + "_reset": old[k + "_reset"]})
        if not (isinstance(a, (int, float)) and isinstance(b, (int, float))) or b >= a:
            continue
        rb = reset_at(new.get(k + "_reset"), t)
        if ra is not None and rb is not None and ra > t and abs(ra - rb) < SAME_WINDOW_SEC:
            out[k] = a
    return out


JUMP, DOUBT_SEC = 5, 7200


def _week(old: dict, new: dict, t: float) -> dict:
    """The week's part of `new`, checked against the cached one while that window still runs. A small fall is an
    older reading: the cached % stays. A fall of more than JUMP points (Claude can reset a week early and keep its
    reset time), or after one a jump back up (an idle chat still showing the old week), needs a second reading: until
    then the cached % stays and `doubt` holds the new one. The /usage page, or the other source, agreeing settles it
    (usagewatch reads the page for it at once); so do DOUBT_SEC in which the page never answered. A figure the page
    has refuted (`refuted`) is not asked about again."""
    a, b, page = old.get("week"), new.get("week"), not new.get("source")
    end = reset_at(old.get("week_reset"), float(old.get("at") or t))
    num = lambda v: isinstance(v, (int, float))   # noqa: E731
    if not num(a) or end is None or end <= t:
        return new
    keep = {**new, **{k: old[k] for k in ("week", "week_reset", "doubt", "fell", "refuted") if k in old}}
    if not num(b):
        return keep
    took = {"week_reset": old["week_reset"], **new, **({"fell": True} if b < a or old.get("fell") else {})}
    if not (b < a - JUMP or old.get("fell") and b > a + JUMP):      # no jump: the page's word ends a doubt
        if b >= a:
            keep.update({k: new[k] for k in ("week", "week_reset") if k in new})
        if page and (d := keep.pop("doubt", None)) and d["week"] > b:
            keep["refuted"] = d["week"]
        return keep
    if not page and old.get("refuted") is not None and abs(old["refuted"] - b) <= JUMP:
        return keep
    d = old.get("doubt")
    if d and (abs(d["week"] - b) <= JUMP and (page or d["page"]) or t - d["at"] >= DOUBT_SEC):
        return took
    return {**keep, "doubt": d if d and abs(d["week"] - b) <= JUMP else {"week": b, "page": page, "at": t}}


def store(account: str, reading: dict, path: Path | None = None, now: float | None = None) -> None:
    """Merge one reading into the cache, under a lock. A failed read keeps the last good numbers."""
    path = path or cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_suffix(".lock"), "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        d = read_cache(path)
        row = dict(d.get(account) or {})
        t = time.time() if now is None else now
        if reading.get("error"):
            for k in ("kind", "hold_until"):
                row.pop(k, None)
            row.update({k: reading[k] for k in ("error", "kind", "hold_until") if reading.get(k) is not None}, tried=t)
        else:
            asked = row.get("asked")
            row = {**_week(row, _window_max(row, reading, t), t), "at": t, "tried": t}
            if asked:
                row["asked"] = asked
        if not reading.get("source"):
            row["asked"] = t                  # the /usage page was asked
        d[account] = row
        tmp = path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(d, indent=1))
        tmp.replace(path)


def may_probe(row: dict, now: float, force: bool = False) -> bool:
    """The one rule every reader on the machine follows: a login is read at most every 10 min (r: every
    2 min), and never while Claude's usage page told it to wait."""
    if (row.get("hold_until") or 0) > now:
        return False
    return now - (row.get("tried") or 0) >= (FORCE_GAP if force else REFRESH_EVERY)


class Refresh:
    """Re-read these config dirs at once; `done` counts readings landed (each is in the cache when counted).
    Each is read under its own machine-wide lock and only when `may_probe` allows, so every tab, Home and
    `ak usage --read` share one reading; one that is not due lands at once with its cached row."""

    def __init__(self, dirs: list[str], cwd: Path, reader=probe, path: Path | None = None, force: bool = True):
        self.dirs, self.cwd, self.reader, self.path, self.force = list(dirs), cwd, reader, path, force
        self.done = 0
        self.landed: set = set()          # dirs whose reading (or failure) is in the cache
        self.failed: dict = {}            # dir -> why its re-read failed
        self.ended: float | None = None
        self.wall = time.time()
        self._lock = threading.Lock()
        self.threads = [threading.Thread(target=self._one, args=(a,), daemon=True) for a in self.dirs]
        for t in self.threads:
            t.start()

    def _one(self, account: str) -> None:
        import hashlib
        row: dict = {}
        err = None
        try:
            path = self.path or cache_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            key = hashlib.sha1(account.encode()).hexdigest()[:10]
            with open(path.parent / f"usage-probe-{key}.lock", "w") as lk:
                fcntl.flock(lk, fcntl.LOCK_EX)    # another tab reading it now: wait and take its reading
                if may_probe(read_cache(path).get(account) or {}, time.time(), self.force):
                    try:
                        reading = self.reader(account, self.cwd)
                    except Exception as e:  # noqa: BLE001 - a reader bug shows on the row, it never hangs the tab
                        reading = {"error": str(e)[:120]}
                    store(account, reading, path)
                row = read_cache(path).get(account) or {}
        except Exception as e:  # noqa: BLE001 - disk full etc. must still land, or `running` sticks forever
            err = str(e)[:120] or type(e).__name__
        finally:
            self._land(account, row, err)

    def _land(self, account: str, row: dict, err: str | None) -> None:
        with self._lock:
            if err:
                self.failed[account] = err
            elif row.get("error") and row.get("kind") != "busy" and (row.get("tried") or 0) >= self.wall \
                    and (row.get("at") or 0) < self.wall:
                self.failed[account] = row["error"]
            self.landed.add(account)
            self.done += 1
            if self.done == len(self.dirs):
                self.ended = time.time()

    @property
    def running(self) -> bool:
        return self.done < len(self.dirs)

    def wait(self, timeout: float | None = None) -> None:
        for t in self.threads:
            t.join(timeout)


# ---------------------------------------------------------------- what the tab shows
GREEN, ORANGE, RED, GREY = "38;5;40", "38;5;208", "38;5;196", "38;5;240"
_RESET = re.compile(r"^(?:([A-Z][a-z]{2}) (\d{1,2}),? (?:at )?)?(\d{1,2})(?::(\d{2}))?\s*([ap]m)"
                    r"(?:\s*\(([\w/+-]+)\))?(?:\s*·.*)?$")     # newer /usage adds ' (Asia/Kolkata) · 3h 54m of 5h'


def bar(p: int, colour: bool, width: int = BAR_W) -> str:
    f = min(width, max(0, round(p * width / 100)))
    code = RED if p >= 85 else ORANGE if p >= 60 else GREEN
    return term.paint("█" * f, code, colour) + term.paint("░" * (width - f), GREY, colour)


def reset_at(text: str, read_at: float) -> float | None:
    """'5:40am' or 'Nov 18, 9:30pm', as read at `read_at` -> the epoch of that reset (local time, or the zone the
    screen names: '4:40am (Asia/Kolkata) · 3h 54m of 5h'). A time alone is the next one after the reading;
    a date more than a day before the reading is next year's. An epoch (the status-line feed) is itself."""
    if isinstance(text, (int, float)):
        return float(text)
    m = _RESET.match((text or "").strip())
    if not m:
        return None
    mon, day, h, mi, ap, zone = m.groups()
    h = int(h) % 12 + (12 if ap == "pm" else 0)
    tz = None
    if zone:
        try:
            from zoneinfo import ZoneInfo
            tz = ZoneInfo(zone)
        except Exception:  # noqa: BLE001 - an unknown zone name: read it as local time
            tz = None
    ref = _dt.datetime.fromtimestamp(read_at, tz)
    try:
        if mon:
            t = _dt.datetime.strptime(f"{mon} {day} {ref.year} {h}:{mi or '00'}", "%b %d %Y %H:%M").replace(tzinfo=tz)
            if t.timestamp() < read_at - 86400:
                t = t.replace(year=ref.year + 1)
            return t.timestamp()
    except ValueError:
        return None
    t = ref.replace(hour=h, minute=int(mi or 0), second=0, microsecond=0)
    while t.timestamp() < read_at:
        t += _dt.timedelta(days=1)
    return t.timestamp()


def time_left(secs: float) -> str:
    m = max(0, int(secs + 59) // 60)
    return f"{m // 1440}d {m % 1440 // 60}h" if m >= 1440 else f"{m // 60}h {m % 60}m" if m >= 60 else f"{m}m"


def busy_line(refresh, ss: list[dict], colour: bool, now: float) -> str:
    if refresh is None:
        return ""
    from agentrykit import logins
    n = len(refresh.dirs)
    noun = logins.get().tab_noun + ("" if n == 1 else "s")
    if refresh.running:
        blocks = "".join(term.paint("██████", GREEN, colour) if a in refresh.landed else term.paint("░░░░░░", GREY, colour)
                         for a in refresh.dirs)
        return (f"  {term.paint('⟳ re-reading', ORANGE, colour)} {blocks} {len(refresh.landed)}/{n} "
                f"{noun} · {int(now - refresh.wall)}s")
    if refresh.ended and now - refresh.ended < 120:
        k = len(refresh.failed)
        return (f"  {term.paint(f'✓ re-read {n} {noun} in {int(refresh.ended - refresh.wall)} s', GREEN, colour)}"
                + (term.paint(f"  ({k} failed, see below)", RED, colour) if k else ""))
    return ""


def clock_at(t: float, now: float) -> str:
    """A reset time as a clock: '14:30' within a day, else 'Thu 09:00'."""
    d = _dt.datetime.fromtimestamp(t)
    return f"{d:%H:%M}" if t - now < 86400 else f"{d:%a %H:%M}"


def usage_lines(label: str, d: str, r: dict, refresh, colour: bool, now: float, stale_min: int = 30, after: str = "",
                week=lambda p: (p, "")) -> list[str]:
    """One login's part of the page: its heading (`after` = said behind it), then both windows with their bars.
    `week`: the % to show for the week, and a note behind it."""
    head = "  " + term.paint(label, "1", colour)
    if refresh is not None and refresh.running and d not in refresh.landed:
        head += "  " + term.paint("⟳ reading…", ORANGE, colour)
    elif r.get("kind") == "busy" and (r.get("hold_until") or 0) > now:
        head += "  " + term.paint(r["error"], ORANGE, colour)
    elif r.get("error") and r.get("kind") != "busy" and (r.get("tried") or 0) > (r.get("at") or 0):
        head += "  " + term.paint(f"✗ re-read failed: {r['error'][:80]}", RED, colour)
    head += after
    if not r.get("at"):
        return [head + "  " + term.paint("never read successfully", RED, colour),
                "    " + term.paint("couldn't read its usage yet", "2", colour)]
    mins = int(now - r["at"]) // 60
    if mins > stale_min:                                  # an old number is never shown as if fresh
        head += "  " + term.paint(f"STALE: read {mins} min ago", RED, colour)
    else:
        head += "  " + (term.paint(f"read {mins} min ago (re-reading failed since)", ORANGE, colour)
                        if mins >= 15 and r.get("kind") != "busy" else term.paint(f"read {mins} min ago", "2", colour))
    out = [head]
    for key, lbl in (("five", "This 5 hours"), ("week", "This week")):
        p, note = r.get(key), ""
        if not isinstance(p, int):
            out.append(f"    {lbl:<13} " + term.paint("couldn't read it yet", "2", colour))
            continue
        if key == "week":
            p, note = week(p)
        t = reset_at(r.get(f"{key}_reset") or "", r["at"])
        rv = ("reset time unknown" if t is None else "this window has reset since; re-reading" if t <= now
              else f"resets in {time_left(t - now)} ({clock_at(t, now)})")
        out.append(f"    {lbl:<13} {bar(p, colour)}  {p:>3}% used  {100 - p}% left   {term.paint(rv, '2', colour)}"
                   + (term.paint(f"  ({note})", ORANGE, colour) if note else ""))
    return out


def short_dir(d: str) -> str:
    return d.replace(str(Path.home()), "~", 1) if d.startswith(str(Path.home()) + "/") else d


def usage_block(projs, ss, cache, refresh, *, colour: bool, now: float, name: str, clock: str) -> list[str]:
    out = [f"{term.paint(name.upper() + ' STATUS', '1', colour)}  {clock}", "",
           term.paint("HOW MUCH CLAUDE IS LEFT", "1", colour)
           + term.paint(f"  ({_every_line(projs)} · press r to re-read now)", "2", colour)]
    b = busy_line(refresh, ss, colour, now)
    from agentrykit import logins
    return out + ([b] if b else []) + logins.get().tab_usage(projs, ss, cache, refresh, colour, now)


def _every_line(projs) -> str:
    from agentrykit import usagewatch as UW
    n = min((UW.every_min(c) for _n, _r, c in projs), default=UW.READ_EVERY_MIN)
    from agentrykit import logins
    return f"{logins.get().tab_every}re-read every {n} min in the background" if n > 0 else "re-read every 10 min while open"


def stale_min(projs) -> int:
    """usage.stale_min of the first project; 30 without one."""
    from agentrykit import usagewatch as UW
    try:
        return UW.stale_min(projs[0][2])
    except Exception:  # noqa: BLE001 - no project, or a broken config: the default
        return 30


# ---------------------------------------------------------------- the rest of the page
_WORKING = re.compile(r"esc to interrupt|… \(\d+(h|m|s)")
_HELPER = re.compile(r"^\s*◯ .* \d+[hms]( \d+[ms])? · ")
_SHELLS = re.compile(r"(\d+) shells?")


def pane_state(screen: str) -> str:
    """What a chat is doing, from the last 12 non-blank lines of its pane (the same signs Claude Code shows)."""
    tail = [ln for ln in screen.splitlines() if ln.strip()][-12:]
    if any(_WORKING.search(ln) for ln in tail):
        return "working"
    ag = sum(1 for ln in tail if _HELPER.search(ln))
    if ag:
        return f"working ({ag} helper agent{'s' if ag > 1 else ''})"
    bg = [m.group(1) for ln in tail for m in [_SHELLS.search(ln)] if m]
    if bg:
        n = int(bg[-1])
        return f"running {n} background job{'s' if n > 1 else ''}"
    return "waiting"


_LAUNCH = re.compile(r"agentrykit launch (\S+)")


def chats(cfg: dict) -> list[tuple[str, str, str]]:
    """(role, Claude config dir, state) of every chat running for this project. A worker pane carries its role and
    config dir; the top chat is known by its start command (`ak launch <role>`)."""
    from agentrykit import launch as L
    from agentrykit import logins
    out = []
    try:
        if L.has_session(cfg):
            fmt = L.SEP.join(["#{pane_id}", "#{" + L.OPT_ROLE + "}", "#{" + L.OPT_ACCOUNT + "}",
                              "#{pane_start_command}"])
            for line in L.tmux("list-panes", "-s", "-t", f"={L.session_name(cfg)}", "-F", fmt,
                               check=False).splitlines():
                pid, role, acc, cmd = (line.split(L.SEP) + ["", "", "", ""])[:4]
                m = _LAUNCH.search(cmd)
                if not (role or m):
                    continue
                role = role or m.group(1)
                acc = acc or logins.get().role_login(cfg, role)
                out.append((role, str(Path(acc).expanduser()) if acc else default_account(),
                            pane_state(L.tmux("capture-pane", "-p", "-t", pid, check=False))))
        from agentrykit import board as B
        from agentrykit import headless as H
        root = cfg.get("project", {}).get("root")
        if root:
            out += [(w.get("role") or "?", str(w.get("account") or ""), "working (headless)")
                    for w in H.running(B.kit_state_dir(Path(root), cfg))]
    except Exception:  # noqa: BLE001 - no tmux, no session: no chats
        pass
    return out


def who_lines(cfg: dict, ss: list[dict], colour: bool, prefix: str = "") -> list[str]:
    from agentrykit import logins
    by: dict = {}
    for role, acc, st in chats(cfg):
        by.setdefault(role.capitalize(), []).append(logins.get().tab_who(ss, acc) + term.paint(st, "2" if st == "waiting" else GREEN, colour))
    out = [f"  {prefix + role:<12} " + ",  ".join(v) for role, v in by.items()]
    idle = [r.capitalize() for r in (cfg.get("roles") or {}) if r.capitalize() not in by]
    if idle:
        out.append("  " + term.paint(f"{prefix}Not started: " + ", ".join(idle), "2", colour))
    return out


def connector_lines(root: Path, cfg: dict, colour: bool, prefix: str = "") -> list[str]:
    """The claude.ai connectors each running chat loaded (agentrykit.connectors)."""
    from agentrykit import board as B
    from agentrykit import connectors as K
    try:
        rows = K.report(cfg, B.kit_state_dir(root, cfg))
    except Exception:  # noqa: BLE001 - no tmux, no session, an unreadable transcript: nothing to show
        return []
    return [f"  {prefix + label:<16} " + term.paint(K.describe(found), "2" if not found else GREEN, colour)
            for label, found in rows]


def _tickets(root: Path, cfg: dict) -> list[dict]:
    from agentrykit import board as B
    try:
        return B.board_for(root, cfg).all()
    except Exception:  # noqa: BLE001 - an unreadable board shows as empty, the tab keeps drawing
        return []


def _short(s: str, n: int = 60) -> str:
    import textwrap
    return textwrap.shorten(" ".join(str(s).split()), n) if s else ""


def needs_lines(ts: list[dict], colour: bool, prefix: str = "", key: str | None = None) -> list[str]:
    """`key`: the project's ticket key (ACME-3); default this project's."""
    from agentrykit import board as B
    out = []
    for t in ts:
        if t.get("status") != "blocked":
            continue
        n = t.get("notes") or []
        why = (n[-1].get("text") if isinstance(n[-1], dict) else str(n[-1])) if n else ""
        out.append(f"  {prefix}{term.paint(B.shown(t['id'], key), RED, colour)} {_short(t.get('title', ''))}"
                   + (f"  {term.paint(_short(why), '2', colour)}" if why else ""))
    return out


def tasks_line(ts: list[dict], now: float) -> str:
    c = lambda s: sum(1 for t in ts if t.get("status") == s)  # noqa: E731
    q = [t for t in ts if t.get("status") in ("new", "triaged")]
    claimed = sum(1 for t in q if t.get("owner"))
    since = _dt.datetime.fromtimestamp(now - 86400).isoformat(timespec="seconds")
    done = sum(1 for t in ts if t.get("status") == "done" and str(t.get("done_at") or "")[:19] >= since)
    return (f"{c('in-progress')} being worked on · {c('review')} in review · {len(q) - claimed} queued"
            + (f" (+{claimed} claimed, not started)" if claimed else "") + f" · {done} done in the last 24 h")


def release_line(root: Path) -> str:
    def git(*a):
        return subprocess.run(["git", "-C", str(root), *a], capture_output=True, text=True, timeout=5).stdout.strip()
    try:
        tag = git("describe", "--tags", "--abbrev=0")
        when = git("log", "-1", "--format=%cd", "--date=format:%d %b", tag) if tag else ""
    except (OSError, subprocess.SubprocessError):
        tag = when = ""
    return f"newest tag: {tag} ({when})" if tag else "newest tag: none"


_RUNNER: dict = {}


def runner_line(root: Path) -> str | None:
    """Where this repo's GitHub workflows run (repo variable RUNNER), cached 5 min; None without workflows."""
    if not (root / ".github" / "workflows").is_dir():
        return None
    hit = _RUNNER.get(str(root))
    if hit and time.time() - hit[0] < 300:
        return hit[1]
    v = "?"
    if shutil.which("gh"):
        try:
            r = subprocess.run(["gh", "variable", "get", "RUNNER"], cwd=root, capture_output=True, text=True, timeout=8)
            v = r.stdout.strip() if r.returncode == 0 else "github (no RUNNER variable)"
            v = "self (your own runner)" if v == "self" else v if v.startswith("github") else f"github ({v})"
        except (OSError, subprocess.SubprocessError):
            pass
    _RUNNER[str(root)] = (time.time(), v)
    return v


def heads_up(projs, now: float) -> list[str]:
    from agentrykit._ccommon import mem_available_gb, read_events
    w = []
    mem = mem_available_gb()
    if mem is not None and mem < 12:
        w.append(f"Free memory is low ({mem:.0f} GB). Close a few chats you aren't using.")
    since = _dt.datetime.fromtimestamp(now - 6 * 3600).astimezone()
    for name, root, cfg in projs:
        try:
            from agentrykit import launch as L
            from agentrykit import logins
            from agentrykit import watcher
            if L.has_session(cfg) and watcher.running_pid(root) is None:
                w.append(f"{name}: the watcher isn't running, so tickets won't start by themselves (ak up).")
            ev = read_events(root, since, logins.get().event)
        except Exception:  # noqa: BLE001
            ev = []
        if ev:
            did = ev[-1].get("did") or []
            w.append(f"{name}: {logins.get().event_says} in the last 6 hours: {_short('; '.join(map(str, did)), 100)}")
    return w


def machine_lines() -> list[str]:
    from agentrykit._ccommon import mem_available_gb
    try:
        l1, l5, _ = os.getloadavg()
        load = f"load {l1:.1f} / {l5:.1f} (1 / 5 min) on {os.cpu_count() or '?'} cores"
    except OSError:
        load = "load unknown"
    total = None
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemTotal:"):
                total = int(line.split()[1]) / 1024 / 1024
    except OSError:
        pass
    avail = mem_available_gb()
    mem = (f"memory {avail:.1f} GB free of {total:.0f} GB" if avail is not None and total
           else f"memory {avail:.1f} GB free" if avail is not None else "memory unknown")
    return [f"  {load} · {mem}"]


def gate_lines(root: Path, cfg: dict) -> list[str]:
    from agentrykit import slots
    try:
        g = slots.status(root, cfg, nice_over=False)["gate"]
    except Exception:  # noqa: BLE001
        return ["  gate queue unknown"]
    out = [f"  gate {len(g['holders'])}/{g['slots']} running, {len(g['waiting'])} waiting"]
    out += [f"    running: {h.get('label') or 'pid ' + str(h['pid'])} ({h['held_sec'] // 60} min)" for h in g["holders"]]
    out += [f"    waiting: {w.get('label') or 'pid ' + str(w['pid'])} ({w['waited_sec'] // 60} min)" for w in g["waiting"]]
    return out


def rest_block(projs, ss, *, colour: bool, now: float, home: bool) -> list[str]:
    """Everything below the usage: slower to build (tmux captures, git, gh), so it is cached while a re-read runs."""
    B_ = lambda s: term.paint(s, "1", colour)  # noqa: E731
    many = home and len(projs) > 1
    from agentrykit import load
    use = load.read()
    out = ["", B_("THIS COMPUTER")] + load.summary(use)
    out += ["", B_("WHO IS WORKING")]
    for name, _root, cfg in projs:
        out += who_lines(cfg, ss, colour, f"{name} · " if many else "")
    if not projs:
        out.append("  no projects yet (ak init in a project folder)")
    conn = [ln for name, root, cfg in projs for ln in connector_lines(root, cfg, colour, f"{name} · " if many else "")]
    if conn:
        out += ["", B_("CONNECTORS")] + conn
    all_t = {name: _tickets(root, cfg) for name, root, cfg in projs}
    from agentrykit import board as B
    tkeys = {name: B.ticket_key(cfg) for name, _root, cfg in projs}
    from agentrykit import logins
    try:                                      # what the login add-on has to say
        head, note, moved = logins.get().status_lines(now)
    except Exception:  # noqa: BLE001
        moved = []
    if moved:
        out += ["", B_(head) + term.paint(f"  {note}", "2", colour)]
        out += [f"  {m}" for m in moved[-8:]]
    out += ["", B_("NEEDS YOU")]
    need = [ln for name, ts in all_t.items() for ln in needs_lines(ts, colour, f"{name} · " if many else "", tkeys[name])]
    out += need or ["  " + term.paint("Nothing right now.", GREEN, colour)]
    out.append("")
    for name, ts in all_t.items():
        out.append(B_("TASKS") + f"  {name + ': ' if many else ''}{tasks_line(ts, now)}  "
                   + term.paint("(details on the Home tab)", "2", colour))
    out += ["", B_("RELEASE")] + [f"  {name + ': ' if many else ''}{release_line(root)}" for name, root, _c in projs]
    night = logins.get().tab_night(projs, colour)
    out += ["", *night] if night else [""]
    for name, root, _c in projs:
        r = runner_line(root)
        if r:
            out.append(B_("GITHUB RUNNER") + f"  {name + ': ' if many else ''}{r}")
    out += ["", B_("MACHINE")] + machine_lines()
    if use:
        out += ["", B_("LARGEST CHATS") + term.paint("  with everything they started", "2", colour)] + load.by_chat(use)
    for name, root, cfg in projs:
        out += ["", B_("GATE QUEUE") + (f"  {name}" if many else "")] + gate_lines(root, cfg)
    w = heads_up(projs, now)
    if w:
        out += ["", term.paint("HEADS-UP", "1;" + ORANGE, colour)] + [f"  {term.paint('•', ORANGE, colour)} {x}" for x in w]
    return out


def projects(home: bool, root: Path | None) -> list[tuple[str, Path, dict]]:
    """(name, root, cfg) for this project, or for every registered project on Home."""
    from agentrykit import board as B
    if not home:
        cfg = B.kit_config(root)
        return [(str(cfg.get("project", {}).get("name") or root.name), root, cfg)]
    from agentrykit import registry
    out = []
    for p in registry.load():
        if p.missing:
            continue
        try:
            out.append((p.name, p.root, B.kit_config(p.root)))
        except Exception:  # noqa: BLE001 - a broken config is skipped, not fatal
            continue
    return out


def scroll(lines: list[str], top: int, height: int, colour: bool, width: int = 0) -> list[str]:
    """The window of `lines` from `top` that fits `height` rows, with the scroll hint on the last row.

    With `width`, a line longer than the pane counts as the rows it wraps to, so the window never overflows the
    pane and pushes its own top line off the screen."""
    rows = [max(1, -(-term.width(x) // width)) if width > 0 else 1 for x in lines]
    if sum(rows) <= height:
        return lines
    last = len(lines)                              # the furthest `top` whose rest fits above the hint
    used = 0
    while last > 0 and used + rows[last - 1] <= height - 1:
        last -= 1
        used += rows[last]
    top = max(0, min(top, last))
    view, used = [], 0
    for x, r in zip(lines[top:], rows[top:]):
        if used + r > height - 1:
            break
        view.append(x)
        used += r
    more = len(lines) - top - len(view)
    short = 0 < width < 56
    hint = (f"↓ {more} more lines" + ("" if short else ": ↓ / PgDn to scroll") if more > 0
            else "↑ more above" if short else "↑ / PgUp to scroll back")
    return view + ["  " + term.paint(hint, "2", colour)]


# ---------------------------------------------------------------- the live tab
def page(projs, ss, refresh, rest: list[str] | None, *, colour: bool, home: bool, now: float | None = None,
         clock: str | None = None) -> tuple[list[str], list[str]]:
    """(the whole page, the rest block it used). Pass `rest` to reuse a cached one (fast mode while re-reading)."""
    now = time.time() if now is None else now
    clock = clock or _dt.datetime.now().strftime("%a %d %b, %H:%M")
    name = "Home" if home else projs[0][0] if projs else "status"
    top = usage_block(projs, ss, read_cache(), refresh, colour=colour, now=now, name=name, clock=clock)
    if rest is None:
        rest = rest_block(projs, ss, colour=colour, now=now, home=home)
    return top + rest, rest


def run(home: bool, root: Path | None, out=None, once: bool = False) -> int:
    try:
        os.nice(max(0, NICE - os.nice(0)))
    except OSError:
        pass
    out = out or sys.stdout
    colour = term.colour_on(out)
    from agentrykit import logins
    who = logins.get()
    projs = projects(home, root)
    ss = who.tab_rows(projs)
    dirs = who.tab_read(ss)
    cwd = probe_dir()

    if once:
        lines, _ = page(projs, ss, None, None, colour=colour, home=home)
        out.write("\n".join(lines) + "\n")
        return 0
    from agentrykit.boardpane import _Keys, in_sight

    def due() -> bool:
        c, t = read_cache(), time.time()
        return any(may_probe(c.get(a) or {}, t) for a in dirs)

    refresh: Refresh | None = None
    rest: list[str] | None = None
    rest_at = 0.0
    top = 0
    last_draw = 0.0
    looked = float("-inf")
    try:
        with _Keys(out, renew=lambda: not top) as keys:
            while True:
                if (refresh is None or not refresh.running) and due():
                    refresh = Refresh(dirs, cwd, force=False)
                busy = refresh is not None and refresh.running
                want = time.monotonic() - last_draw >= (0.5 if busy else REDRAW_SEC)
                if want and last_draw:            # the first picture and the one after a key are always drawn
                    want = time.monotonic() - looked >= LOOK_SEC
                    if want:
                        looked = time.monotonic()
                        want = in_sight()
                        looked = float("-inf") if want else looked
                if want:
                    stale = rest is None or (not busy and time.monotonic() - rest_at >= REDRAW_SEC)
                    if stale and rest is not None:
                        # config is read again at every refresh: a tab opened before the login was chosen shows it
                        # without a restart. A running re-read keeps its own list.
                        projs = projects(home, root)
                        ss = who.tab_rows(projs)
                        dirs[:] = who.tab_read(ss)
                    lines, rest = page(projs, ss, refresh, None if stale else rest, colour=colour, home=home)
                    if stale:
                        rest_at = time.monotonic()
                    w, h = shutil.get_terminal_size((120, 50))
                    top = max(0, min(top, len(lines) - 1))
                    out.write(term.CLEAR + "\n".join(scroll(lines, top, h, colour, w)))
                    out.flush()
                    if out.isatty():
                        term.scrub()     # a live screen keeps no scrollback
                    last_draw = time.monotonic()
                k = keys.read(0.25 if busy else 1.0)
                if getattr(keys, "resized", False):   # the pane was resized: redraw at the new size now
                    keys.resized = False
                    last_draw = 0.0
                if k == "r" and not busy:
                    try:                      # look at the login again, then read its usage
                        who.tab_recheck(projs, ss)
                    except Exception:  # noqa: BLE001 - a failed look must not stop the re-read
                        pass
                    projs = projects(home, root)
                    ss = who.tab_rows(projs)
                    dirs[:] = who.tab_read(ss)
                    rest = None
                    refresh = Refresh(dirs, cwd)
                    last_draw = 0.0           # redraw at once, the bar at 0
                elif k in ("\x1b[B", "j"):
                    top += 1
                elif k in ("\x1b[A", "k"):
                    top = max(0, top - 1)
                elif k == "\x1b[6~":
                    top += shutil.get_terminal_size((120, 50)).lines - 2
                elif k == "\x1b[5~":
                    top = max(0, top - shutil.get_terminal_size((120, 50)).lines + 2)
                if k:
                    last_draw = 0.0
    except KeyboardInterrupt:
        pass
    return 0


def _cmd(a) -> int:
    root = None
    if not a.home:
        from agentrykit import board as B
        root = B.project_root()
    from agentrykit import cockpitbar as CB
    CB.background()
    return run(a.home, root, once=a.once)


def _usage_cmd(a) -> int:
    """`ak usage`: the machine's one usage file, for any tool. Reads go through the same gate as the tabs."""
    accs = [str(Path(x).expanduser()) for x in (a.account or [])]
    if a.read:
        if not accs:
            from agentrykit import logins
            accs = logins.get().tab_read(logins.get().tab_rows(projects(True, None)))
        Refresh(accs, probe_dir(), force=a.force).wait(PROBE_TIMEOUT + 15)
    c = read_cache()
    if not a.line:
        sys.stdout.write(json.dumps({k: v for k, v in c.items() if not accs or k in accs}, indent=1) + "\n")
        return 0
    for acc in accs:
        r = c.get(acc) or {}
        f = [r.get("five"), r.get("five_reset"), r.get("week"), r.get("week_reset"), int(r["at"]) if r.get("at") else None]
        print("|".join("" if v is None else str(v) for v in f) + "|" + str(r.get("kind") or ""))
        if r.get("error") and (r.get("tried") or 0) > (r.get("at") or 0):
            print(r["error"], file=sys.stderr)
    return 0


def register(sub) -> None:
    u = sub.add_parser("usage", help="the machine's one Claude usage file (every tab, Home and other tools read "
                                     "it); --read re-reads it when it is due (at most every 10 min, never while Claude's usage page says wait)")
    u.add_argument("--read", action="store_true", help="read again first, when it is due (one shared reader)")
    u.add_argument("--force", action="store_true", help="with --read: an r press (re-read anything older than 2 min)")
    u.add_argument("--account", action="append", help="only this Claude config dir")
    u.add_argument("--line", action="store_true",
                   help="one line: five|five_reset|week|week_reset|read_at|kind (why it failed on stderr)")
    u.set_defaults(func=_usage_cmd)
    p = sub.add_parser("statustab", help="the cockpit's Status tab: how much Claude is left, chats, tickets, "
                                          "machine, gate queue (r re-reads now)")
    p.add_argument("--home", action="store_true", help="every project (the Home session's tab)")
    p.add_argument("--once", action="store_true", help="print it once and exit")
    p.set_defaults(func=_cmd)
