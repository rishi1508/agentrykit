"""Watchdogs: six small guards the watcher runs on their own schedules (ported from a working team's
timers with the same rules; every threshold is a `[watchdogs]` key, changed in Settings > Watchdogs).

  memguard   free RAM, memory pressure (PSI) and free disk, read once per machine (state and log in
             _home/watchdogs/, whichever project's watcher comes first) and posted once to each project's channel:
             one post per kind, re-posted at most every mem_repost_min (the RAM warning: mem_warn_repost_min, also
             across a recovery), and "back to normal" once it has been a GB above the warning line, with no
             pressure, for mem_recover_min. The RAM warning and the pressure alarm need two readings in a row;
             swap alone is never an alarm. Under mem_early_gb one line goes to a single chat, the top chat of the
             project whose chat uses the most memory, with that chat and its largest program; again after
             mem_early_repost_min or another GB lost. It stops nothing. Under disk_warn_gb free (and tmp_clean on) it also removes finished
             chats' temp folders (/tmp/claude-<uid>/s/<id>/) at most once per mem_repost_min: see tmp_clean().
  renderer   a process whose executable sits under one of renderer_exe_dirs (default: a Playwright browser
             install) with RSS above renderer_gb is stopped (TERM, then KILL after renderer_term_wait_sec), the
             lead is told on the channel and the ticket gets a note. Dry (log only) until renderer_live_after
             (unix time) has passed; 0 = always dry. Never any other browser: the match is the binary's path.
  sitewatch  each of site_urls must answer 200 ("<url> :: <text>": the page must contain <text>;
             "<url> :: json:version": JSON with a "version" like 1.2.3). A failure is re-checked after
             site_retry_sec; a confirmed one is one URGENT post to the assistant and the lead, re-posted every
             site_repost_min while the failing set is the same, and a plain post when all answer again.
  recover    when no `claude` process runs at all (a crash or a reboot), runs recover_command (default `ak up`)
             once per boot or desktop session, then recover_after_command after recover_settle_sec, and posts one
             line. At most recover_tries tries, recover_gap_min apart; the last failure is posted once.
  idlewatch  work that is stuck, at most one post per condition per idle_repost_min, to the lead:
             QUEUE    the oldest job waiting for a slot has waited idle_queue_wait_min while nobody live holds a
                      slot of that kind or the holder has run idle_hold_min (a gate holder: only once it has no live
                      child processes and no gate log of its run grew within idle_hold_min)
             NOMERGE  no merge for idle_no_merge_hours while developer tickets are in progress or in review (quiet
                      while merges are frozen, bar tickets on the freeze's allow-list; the freeze is said once as
                      FROZEN; parked tickets never count) (main
                      moving counts as a merge, a running or queued gate as movement, a review ticket already on
                      main is done); NOMERGE, GATEFAIL and a gated role's UNDER are quiet while a gate holds or
                      merges wait for the gate slot
             GATEFAIL the newest gate run failed idle_gate_fail_min ago (and under idle_gate_fail_max_hours),
                      no gate runs now and nothing merged since
             UNDER-r  role r has queued tickets, runs below its cap and dispatch would start none, for
                      idle_under_min (the cap dispatch applies now: review backlog and gate throughput; quiet for a
                      gated role while a gate runs, and while r's tickets reached review in idle_under_progress_min)
  usage      every usage_every_min, one line of the login's usage windows appended to <state>/watchdogs/usage-history.jsonl.

Posts go to the team channel (`ak channel`); with channel.enabled off they also go to the top chat as watch alerts.
State and logs: <state>/watchdogs/. `ak watchdog status|run|history`; the cockpit: W, or `:` "watchdog".
"""
from __future__ import annotations

import contextlib
import datetime as _dt
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from agentrykit import procfs

from agentrykit._ccommon import cfg_get, file_lock, log_event, read_events, state_dir
from agentrykit.sleepclock import awake

NAMES = ("memguard", "renderer", "sitewatch", "recover", "idlewatch", "usage")
TITLES = {"memguard": "Memory and disk guard", "renderer": "Renderer guard", "sitewatch": "Site watch",
          "recover": "Crash recovery", "idlewatch": "Idle watch", "usage": "Usage history"}
# (enabled key, every key, every unit in seconds); sitewatch has no switch: no urls = off
_SCHED = {"memguard": ("mem_enabled", "mem_every_sec", 1), "renderer": ("renderer_enabled", "renderer_every_sec", 1),
          "sitewatch": ("", "site_every_min", 60), "recover": ("recover_enabled", "recover_every_min", 60),
          "idlewatch": ("idle_enabled", "idle_every_min", 60), "usage": ("usage_enabled", "usage_every_min", 60)}
BACKGROUND = ("sitewatch", "recover")    # slow (network, sleeps): run as their own process, never in the watcher's loop
GB_KB = 1048576


def k(cfg: dict, key: str, default=None):
    return cfg_get(cfg, f"watchdogs.{key}", default)


def wd_dir(root: Path) -> Path:
    d = state_dir(root) / "watchdogs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _load(root: Path) -> dict:
    try:
        return json.loads((wd_dir(root) / "state.json").read_text())
    except (OSError, ValueError):
        return {}


def _save(root: Path, st: dict) -> None:
    f = wd_dir(root) / "state.json"
    tmp = f.with_name(f"state.json.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(st, indent=1, sort_keys=True))
    os.replace(tmp, f)


def _update(root: Path, name: str, fn):
    """Read-modify-write one watchdog's part of state.json under the lock; fn(part) -> result."""
    with file_lock(wd_dir(root) / "state.lock"):
        st = _load(root)
        part = st.setdefault(name, {})
        out = fn(part)
        _save(root, st)
    return out


def log(root: Path, name: str, line: str) -> None:
    f = wd_dir(root) / f"{name}.log"
    try:
        if f.exists() and f.stat().st_size > (1 << 20):
            f.replace(f.with_suffix(".log.1"))
        with f.open("a") as fh:
            fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {line}\n")
    except OSError:
        pass


def post(root: Path, cfg: dict, name: str, body: str, to: list[str], urgent: bool = False) -> None:
    """One channel post as "<Title> (watchdog)"; with the channel off the top chat hears it as a watch alert too."""
    try:
        from agentrykit import channel as CH
        CH.post(root, body, sender=f"{TITLES[name]} (watchdog)", to=to, urgent=urgent)
        if CH.enabled(cfg):
            return
    except Exception as e:  # noqa: BLE001 - a broken channel must not hide the alarm
        log(root, name, f"channel post failed: {type(e).__name__}: {e}")
    try:
        log_event(root, "watch.alert", what=f"{TITLES[name]}: {' '.join(body.split())[:300]}")
    except Exception:  # noqa: BLE001
        pass


# ================================================================ memguard

def _meminfo_kb(path: str) -> int | None:
    try:
        for line in Path(path).read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return None


def _psi(path: str) -> tuple[int | None, int | None]:
    some = full = None
    try:
        for line in Path(path).read_text().splitlines():
            m = re.search(r"avg10=([\d.]+)", line)
            if m and line.startswith("some"):
                some = int(float(m.group(1)))
            elif m and line.startswith("full"):
                full = int(float(m.group(1)))
    except OSError:
        pass
    return some, full


def _disk_free_gb(path: str) -> int | None:
    try:
        s = os.statvfs(path)
        return int(s.f_bavail * s.f_frsize // (1 << 30))
    except OSError:
        return None


def machine_dir() -> Path:
    """_home/watchdogs/: the machine's own watchdog state (memguard reads one machine, not one project)."""
    from agentrykit.projects import home_dir
    d = home_dir() / "watchdogs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def disk_keep() -> str:
    """_home/disk-keep.txt, one line each: what nobody may remove to free space. Said in every low-disk warning."""
    try:
        text = (machine_dir().parent / "disk-keep.txt").read_text()
    except OSError:
        return ""
    lines = [x.strip().rstrip(".") for x in text.splitlines() if x.strip() and not x.lstrip().startswith("#")]
    return f" NEVER remove: {'; '.join(lines)}." if lines else ""


def _gb(x: float) -> str:
    return f"{round(x, 1):g}"


DISK_WARN_GAP = 6 * 3600   # every post wakes every chat: the disk warning repeats after this long, or sooner
DISK_WARN_DROP = 3         # when this many more GB are gone since the last one
TMP_POST_BYTES = 1 << 30   # a temp clean-up that freed less, or a smaller kept folder, is only logged
MEM_NEWS_SEC = 120      # a machine alarm older than this is not posted by a project that missed it (no replay)


def memguard(root: Path, cfg: dict, *, meminfo: str = "/proc/meminfo", psi: str = "/proc/pressure/memory",
             disk_gb: int | None = -1, now: float | None = None, tmp_root: str | None = None) -> list[str]:
    """One pass. RAM, pressure and disk are the machine's: every project's watcher calls this, but the reading
    and the decision happen once per mem_every_sec for the whole machine, under a lock in _home/watchdogs/
    (5 watchers posted each fact within seconds and each flapped on its own). Each project then posts the
    machine's new alarms to its own channel once. Returns the kinds this project posted."""
    now = time.time() if now is None else now
    every = every_sec(cfg, "memguard")
    with file_lock(machine_dir() / "memguard.lock"):
        mf = machine_dir() / "memguard.json"
        try:
            m = json.loads(mf.read_text())
        except (OSError, ValueError):
            m = {}
        at = float(m.get("at", 0))
        if not (at <= now < at + every * 0.75):     # else another watcher read it just now: post what it found
            m["at"] = now
            _mem_read(m, cfg, meminfo, psi, disk_gb, now, tmp_root)
            tmp = mf.with_name(f"memguard.json.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(m, indent=1, sort_keys=True))
            os.replace(tmp, mf)
    events = m.get("events") or []
    out: list[str] = []

    def run(st: dict) -> None:
        seen = int(st.get("seen", 0))
        for e in events:
            mine = not e.get("root") or os.path.realpath(e["root"]) == os.path.realpath(root)
            if mine and e["id"] > seen and now - float(e["at"]) <= MEM_NEWS_SEC:
                post(root, cfg, "memguard", e["msg"], [top_role(cfg)] if e.get("root") else ["all"])
                log(root, "memguard", f"{e['kind']}: posted")
                out.append(e["kind"])
        if events:
            st["seen"] = max(seen, events[-1]["id"])

    from agentrykit.roles import top_role
    _update(root, "memguard", run)
    return out


def _mem_read(st: dict, cfg: dict, meminfo: str, psi: str, disk_gb: int | None, now: float,
              tmp_root: str | None = None) -> None:
    """One machine reading; a new alarm goes to st["events"] for every project to post."""
    warn, crit = float(k(cfg, "mem_warn_gb", 8)), float(k(cfg, "mem_crit_gb", 5))
    psi_some, psi_full = int(k(cfg, "mem_psi_some", 30)), int(k(cfg, "mem_psi_full", 5))
    gap, warn_gap = int(k(cfg, "mem_repost_min", 10)) * 60, int(k(cfg, "mem_warn_repost_min", 30)) * 60
    settle = float(k(cfg, "mem_recover_min", 5)) * 60
    dpath = str(k(cfg, "disk_path", "/") or "/")
    dwarn, dcrit = int(k(cfg, "disk_warn_gb", 25)), int(k(cfg, "disk_crit_gb", 8))
    kb = _meminfo_kb(meminfo)
    some, full = _psi(psi)
    free_gb = _disk_free_gb(dpath) if disk_gb == -1 else disk_gb
    last = st.setdefault("last", {})       # repost stamps, kept through a recovery: the gap always holds
    events = st.setdefault("events", [])

    def emit(kind: str, msg: str, **more) -> None:
        st["seq"] = int(st.get("seq", 0)) + 1
        events.append({"id": st["seq"], "kind": kind, "at": now, "msg": msg, **more})
        del events[:-20]
        _mlog(f"{kind}: {msg}")

    def say(kind: str, msg: str) -> None:
        g = warn_gap if kind == "mem-warn" else gap
        if kind == "disk-warn" and free_gb > float(st.get("disk_said", 0)) - DISK_WARN_DROP:
            g = max(g, DISK_WARN_GAP)
        if kind in last and 0 <= now - float(last[kind]) < g:
            return
        last[kind] = now
        if kind == "disk-warn":
            st["disk_said"] = free_gb
        st["dalarm" if kind.startswith("disk-") else "alarm"] = 1
        emit(kind, msg)

    bad = dbad = 0
    a = None
    if kb is None:
        say("unreadable", f"**MEMORY GUARD: cannot read the available memory** ({meminfo}); I am blind until it reads again.")
        bad = 1
    else:
        a = kb / GB_KB         # unrounded: 8.9 GB is not 9
        if a >= warn:
            st["low"] = 0          # back above the line: the streak starts again
        elif a < crit:
            say("mem-crit", f"**MEMORY GUARD: CRITICAL, only {_gb(a)} GB available.** Stop any emulator or browser NOW "
                            "and keep one agent per project, no more.")
            bad = 1
        else:               # warn only on 2 readings in a row: one dip is not a warning
            st["low"] = int(st.get("low", 0)) + 1
            bad = 1
            if st["low"] >= 2:
                say("mem-warn", f"**MEMORY GUARD: only {_gb(a)} GB available.** Pause your lightest agent "
                                f"now; no new agents, browsers or emulator until it is back above {warn:g} GB. "
                                f"Heavy jobs need {crit:g} GB.")
        if a < float(k(cfg, "mem_early_gb", 4)):
            _mem_early(st, cfg, a, now, emit)
    if (some is not None and some >= psi_some) or (full is not None and full >= psi_full):
        st["psi_n"] = int(st.get("psi_n", 0)) + 1     # one 10 s stall is no thrashing: two readings in a row
        bad = 1
        if st["psi_n"] >= 2 and not (a is not None and a >= warn and _one_run_stalls(st, full, a, now, warn_gap, emit)):
            say("psi", f"**MEMORY GUARD: memory pressure** (stalled {some if some is not None else '?'}% of the last "
                       f"10 s, completely stalled {full if full is not None else '?'}%; "
                       f"{_gb(a) if a is not None else '?'} GB available). The machine is thrashing: pause your lightest agent now.")
    else:
        st["psi_n"] = 0
    if free_gb is not None:
        if free_gb < dcrit:
            say("disk-crit", f"**DISK GUARD: CRITICAL, only {free_gb} GB free on {dpath}.** A build, a gate log "
                             "or an emulator snapshot can fill it and break git, the gate and the chats' own "
                             "writes. Stop starting builds; free space (worktree prune, caches)." + disk_keep())
            dbad = 1
        elif free_gb < dwarn:
            say("disk-warn", f"**DISK GUARD: only {free_gb} GB free on {dpath}** (warns under {dwarn}). Free "
                             "space; avoid large downloads, builds and emulator snapshots until it is back above "
                             f"{dwarn} GB." + disk_keep())
            dbad = 1
        elif free_gb < dwarn + 1:
            dbad = 1        # hysteresis: a GB above the warning line before the disk counts as recovered
    # under the warning line, finished chats' temp folders go (at most once per mem_repost_min)
    if free_gb is not None and free_gb < dwarn and k(cfg, "tmp_clean", True) \
            and not 0 <= now - float(st.get("tmp_at", 0)) < gap:
        st["tmp_at"] = now
        for kind, msg in tmp_clean(cfg, st, now, root=tmp_root):
            emit(kind, msg)
    # recovery: memory alone for memory, the disk alone for the disk. Memory: a GB above the warning line and
    # no pressure for mem_recover_min in a row (else it warns and recovers in a loop)
    if bad or a is None or a < warn + 1:
        st.pop("ok_since", None)
    elif st.get("alarm"):
        since = float(st.setdefault("ok_since", now))
        if now - since >= settle:
            st["alarm"] = 0
            st.pop("ok_since", None)
            emit("mem-ok", f"**MEMORY GUARD: back to normal** ({_gb(a)} GB available, no memory pressure for "
                           f"{settle / 60:g} min). Carry on; heavy jobs still go through the slots.")
    if not dbad and st.get("dalarm") and free_gb is not None:
        st["dalarm"] = 0
        emit("disk-ok", f"**DISK GUARD: back to normal** ({free_gb} GB free on {dpath}).")


def _one_run_stalls(st: dict, full: int | None, a: float, now: float, gap: float, emit) -> bool:
    """Memory is free and one run makes most of the stall: only its project hears it, and nobody is told to
    pause. True: that is the case (said now, or less than `gap` ago)."""
    from agentrykit import load as L
    try:
        u = L.stalled()
    except Exception as e:  # noqa: BLE001 - who stalls is extra: the alarm must go on
        _mlog(f"psi: cannot tell who stalls: {type(e).__name__}: {e}")
        return False
    if not u or u["share"] < max(1, full or 0) / 2:
        return False
    said = st.setdefault("one_run", {})
    if not 0 <= now - float(said.get(u["root"], -gap)) < gap:
        said[u["root"]] = now
        emit("psi-run", f"**MEMORY GUARD: one run of your project stalls on memory**, {u['program'] or 'a program'} of "
                        f"\"{u['chat']}\" ({u['share']:.0f}% of the last 10 s), while {_gb(a)} GB are free. The machine is "
                        "fine and no other chat was told; the run is only slow. With numpy it is mostly its wish for "
                        "large memory blocks: `export NUMPY_MADVISE_HUGEPAGE=0` before the next start.", root=u["root"])
    return True


def _mem_early(st: dict, cfg: dict, a: float, now: float, emit) -> None:
    """One line for the project whose chat uses the most memory; its own watcher posts it to its top chat."""
    said = st.get("early") or {}
    if said and 0 <= now - said["at"] < int(k(cfg, "mem_early_repost_min", 15)) * 60 and a > said["gb"] - 1:
        return
    from agentrykit import load as L
    try:
        u = L.hungriest(now)
    except Exception as e:  # noqa: BLE001 - who uses it is extra: the alarms must go on
        _mlog(f"early: cannot tell who uses the memory: {type(e).__name__}: {e}")
        return
    if not u:
        return
    st["early"] = {"at": now, "gb": a}
    most = f", most of it {u['program']} ({L.gb(u['program_mem'])})" if u["program"] else ""
    emit("mem-early", f"**MEMORY EARLY WARNING: only {_gb(a)} GB available.** The largest user is your project's chat "
                      f"\"{u['chat']}\" with {L.gb(u['mem'])}{most}. If that is a test or a build outside the queue, have "
                      "that chat end it and start it again with `ak slot run -- <command>`. Nothing was stopped.",
         root=u["root"])


def _tmp_root() -> str:
    return f"/tmp/claude-{os.getuid()}/s"


def _open_ticket_text() -> str:
    """Every open (not done, not archived) ticket of every registered project, as one JSON text."""
    from agentrykit import board as B
    from agentrykit import registry as R
    return "\n".join(json.dumps(t) for p in R.load() if not p.missing
                     for t in B.board_for(p.root).all() if t.get("status") != "done")


def _proc_paths() -> set[str]:
    """cwd, exe and open files of this user's live processes, plus the paths in the environment of this one and
    its ancestors (the chat running the check). Unreadable processes, links and fds are skipped."""
    uid, out = os.getuid(), set()
    for p in filter(str.isdigit, os.listdir("/proc")):
        try:
            if os.stat(f"/proc/{p}").st_uid != uid:
                continue
            links = ["cwd", "exe"] + [f"fd/{fd}" for fd in os.listdir(f"/proc/{p}/fd")]
        except OSError:
            continue
        for n in links:
            try:
                out.add(os.readlink(f"/proc/{p}/{n}"))
            except OSError:
                pass
    env = list(os.environ.values())
    pid = _ppid(os.getpid())
    while pid > 1:
        try:
            env.append(procfs.read(pid, "environ").decode("utf-8", "replace"))
        except OSError:
            pass
        pid = _ppid(pid)
    out.update(re.split(r"[\0=:\s]+", "\0".join(env)))
    return out


def _tree(d: str) -> tuple[float, int, bool]:
    """(newest mtime, bytes on disk, has a .git) of everything under d; symlinks are never followed."""
    st = os.lstat(d)
    newest, size, git = st.st_mtime, st.st_blocks * 512, False
    for top, dirs, files in os.walk(d, followlinks=False):
        git = git or ".git" in dirs or ".git" in files
        for n in dirs + files:
            try:
                s = os.lstat(os.path.join(top, n))
            except OSError:
                continue
            newest, size = max(newest, s.st_mtime), size + s.st_blocks * 512
    return newest, size, git


def _vitest_left(tmp: str) -> list[str]:
    """Folders a cut-off vitest run left in tmp: 21 random characters, ours, with nothing but its transform cache inside."""
    out = []
    for n in os.listdir(tmp):
        d = os.path.join(tmp, n)
        if re.fullmatch(r"[\w-]{21}", n, re.ASCII) and os.path.isdir(d) and os.lstat(d).st_uid == os.getuid():
            with contextlib.suppress(OSError):
                if set(os.listdir(d)) in ({"ssr"}, {"web"}, {"ssr", "web"}):
                    out.append(d)
    return sorted(out)


def tmp_clean(cfg: dict, st: dict, now: float, *, root: str | None = None, procs: set[str] | None = None,
              tickets: str | None = None, tmp: str = "") -> list[tuple[str, str]]:
    """Remove the temp folders of finished chats, <root>/<id>/ (default /tmp/claude-<uid>/s/), that every
    check passes: nothing changed for tmp_clean_idle_h, no live process of this user has its cwd, exe or an open
    file inside, no .git inside, not named in an open ticket of any project nor in tmp_clean_keep, not this chat's.
    Returns (kind, post) pairs: one tmp-clean line when it freed 1 GB or more, one tmp-keep line per kept folder
    over 1 GB (once per folder and reason); less is only logged. The same for what vitest left in /tmp. Never signals anything; deletes only the exact folder."""
    tmp = tmp or ("" if root else "/tmp")
    root = root or _tmp_root()
    try:
        if os.path.realpath(root) != os.path.abspath(root) or os.lstat(root).st_uid != os.getuid():
            _mlog(f"tmp-clean: refused {root} (a symlink in its path or not ours)")
            return []
        names = sorted(os.listdir(root))
    except OSError:
        return []
    try:
        text = _open_ticket_text() if tickets is None else tickets
    except Exception as e:  # noqa: BLE001 - boards unread = no proof a folder is unused: clean nothing
        _mlog(f"tmp-clean: skipped, cannot read the boards: {type(e).__name__}: {e}")
        return []
    named = set(re.findall(re.escape(root) + r"/([\w.-]+)", text))
    if procs is None and not procfs.HAS_PROC:
        return []           # no way to see which folders are in use (macOS): remove nothing
    procs = _proc_paths() if procs is None else procs
    keep = [str(x).rstrip("/") for x in (k(cfg, "tmp_clean_keep", []) or [])]
    idle_s = float(k(cfg, "tmp_clean_idle_h", 24)) * 3600
    reported, kept = st.get("tmp_kept") or {}, {}
    freed = n = 0
    out = []
    for d in [os.path.join(root, n) for n in names] + (_vitest_left(tmp) if tmp else []):
        name = os.path.basename(d)
        if os.path.islink(d) or not os.path.isdir(d) or os.path.realpath(d) != d:
            continue
        try:
            newest, size, git = _tree(d)
        except OSError:
            continue
        inside = lambda x: x == d or x.startswith(d + "/")  # noqa: E731
        why = ("holds a git repo or worktree" if git
               else f"changed in the last {idle_s / 3600:g} h" if now - newest < idle_s
               else "a live process uses it" if any(inside(x) for x in procs)
               else "named in an open ticket" if name in named
               else "on watchdogs.tmp_clean_keep" if d in keep else "")
        if why:
            if size >= TMP_POST_BYTES:
                kept[d] = why
                if reported.get(d) != why:
                    out.append(("tmp-keep", f"**DISK GUARD: kept {d}** ({_gb(size / (1 << 30))} GB): {why}."))
            continue
        try:
            shutil.rmtree(d)
        except OSError as e:
            _mlog(f"tmp-clean: {d} not removed: {e}")
        if not os.path.lexists(d):
            freed, n = freed + size, n + 1
            _mlog(f"tmp-clean: removed {d} ({size} bytes)")
    st["tmp_kept"] = kept
    if n and freed < TMP_POST_BYTES:
        _mlog(f"tmp-clean: {n} folders, {_gb(freed / (1 << 30))} GB freed: not posted")
    elif n:
        out.insert(0, ("tmp-clean", f"**DISK GUARD: removed {n} temp folders of finished chats and test runs, "
                                    f"{_gb(freed / (1 << 30))} GB freed** (idle {idle_s / 3600:g} h+, no live process, "
                                    "no git, no open ticket)."))
    return out


def _mlog(line: str) -> None:
    f = machine_dir() / "memguard.log"
    try:
        if f.exists() and f.stat().st_size > (1 << 20):
            f.replace(f.with_suffix(".log.1"))
        with f.open("a") as fh:
            fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {line}\n")
    except OSError:
        pass


# ================================================================ renderer guard

def _exe(pid: int) -> str:
    try:
        return os.readlink(f"/proc/{pid}/exe")
    except OSError:
        return ""


def _rss_kb(pid: int) -> int:
    try:
        for line in open(f"/proc/{pid}/status"):
            if line.startswith("VmRSS:"):
                return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return 0


def _args(pid: int) -> list[str]:
    try:
        return [a.decode("utf-8", "replace") for a in procfs.read(pid, "cmdline").split(b"\0") if a]
    except OSError:
        return []


def _ppid(pid: int) -> int:
    try:
        s = procfs.text(pid, "stat")
        return int(s[s.rindex(")") + 2:].split()[1])
    except (OSError, ValueError, IndexError):
        return 0


def _cwd(pid: int) -> str:
    try:
        return os.readlink(f"/proc/{pid}/cwd")
    except OSError:
        return "?"


def _alive(pid: int) -> bool:
    try:
        return procfs.text(pid, "stat").rsplit(")", 1)[1].split()[0] != "Z"
    except (OSError, IndexError):
        return False


def is_guarded_exe(exe: str, dirs: list[str], only_under: str = "") -> bool:
    """True only for a binary with a path component in `dirs` (and under `only_under`, when given)."""
    if only_under and not exe.startswith(only_under.rstrip("/") + "/"):
        return False
    parts = exe.split("/")
    return any(d and d in parts for d in dirs)


def _owner(pid: int, dirs: list[str]) -> tuple[str, str, str]:
    """(chat name, ticket, cwd of the first ancestor that is not a guarded browser)."""
    chain, p = [], _ppid(pid)
    while p > 1 and p not in chain and len(chain) < 40:
        chain.append(p)
        p = _ppid(p)
    script = next((a for a in chain if not is_guarded_exe(_exe(a), dirs)), None)
    chat = ""
    for a in chain:
        av = _args(a)
        if av and (os.path.basename(av[0]) == "claude" or any("claude-code/cli" in x for x in av[:2])):
            chat = av[av.index("-n") + 1] if "-n" in av[:-1] else f"claude pid {a}"
            break
    where = _cwd(script) if script else "?"
    text = " ".join([chat, where, " ".join(_args(script)) if script else ""])
    m = re.search(r"\b[A-Z][A-Za-z0-9]*-\d+\b", text) or re.search(r"\b[tT]-?(\d{3,5})\b", text)
    tk = (m.group(0) if m.group(0)[:1].isupper() and "-" in m.group(0) else f"T-{m.group(1)}") if m else ""
    return chat or "no chat", tk, where


def renderer(root: Path, cfg: dict, *, now: float | None = None, only_under: str = "",
             proc: str = "/proc") -> list[str]:
    """One pass. Returns a line per process it stopped (or WOULD stop, when dry). Linux only: it needs /proc."""
    if not os.path.isdir(proc):
        return []
    now = time.time() if now is None else now
    limit_kb = int(float(k(cfg, "renderer_gb", 6)) * GB_KB)
    live_after = int(k(cfg, "renderer_live_after", 0) or 0)
    live = live_after > 0 and now >= live_after
    dirs = [str(d) for d in (k(cfg, "renderer_exe_dirs", ["ms-playwright"]) or [])]
    term_wait = float(k(cfg, "renderer_term_wait_sec", 10))
    out: list[str] = []
    hits = []
    for p in filter(str.isdigit, os.listdir(proc)):
        pid = int(p)
        exe = _exe(pid)
        if not exe or not is_guarded_exe(exe, dirs, only_under):
            continue
        kb = _rss_kb(pid)
        if kb > limit_kb:
            hits.append((pid, kb, exe))
    for pid, kb, exe in hits:
        typ = next((a.split("=", 1)[1] for a in _args(pid) if a.startswith("--type=")), "browser")
        chat, tk, where = _owner(pid, dirs)
        gb = f"{kb / GB_KB:.1f} GB"
        what = (f"pid {pid} ({typ}, {gb} RSS, limit {limit_kb / GB_KB:.1f} GB), {chat}" + (f", {tk}" if tk else "")
                + f", cwd {where}, exe {exe}")
        if not live:
            log(root, "renderer", f"DRY WOULD stop {what}")
            out.append(f"DRY {what}")
            continue
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            continue
        end = time.time() + term_wait
        while _alive(pid) and time.time() < end:
            time.sleep(0.5)
        how = "TERM"
        if _alive(pid):
            try:
                os.kill(pid, signal.SIGKILL)
                how = f"KILL after {term_wait:g} s"
            except OSError:
                pass
        log(root, "renderer", f"STOPPED ({how}) {what}")
        out.append(f"STOPPED {what}")
        post(root, cfg, "renderer", f"Renderer guard stopped {typ} {what.split(' (')[0]} at {gb} RSS ({how}); {chat}"
             + (f", {tk}" if tk else "") + f", cwd {where}. Its page crashed; the rest of the run lives.", ["lead"])
        if tk:
            from agentrykit._ccommon import board_note
            board_note(root, tk, f"renderer guard {time.strftime('%H:%M')}: stopped your {typ} pid {pid} at {gb} RSS "
                                 f"(limit {limit_kb / GB_KB:g} GB). Lower the page's memory (fewer frames per page, "
                                 "close pages, --js-flags=--max-old-space-size=4096).")
    return out


# ================================================================ site watch

def _fetch(url: str) -> tuple[int, str]:
    sep = "&" if "?" in url else "?"
    req = urllib.request.Request(f"{url}{sep}sitewatch={int(time.time())}", headers={"User-Agent": "agentrykit-sitewatch"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, r.read(400_000).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, ""
    except Exception as e:  # noqa: BLE001 - DNS, TLS, timeout
        return 0, type(e).__name__


def parse_target(s: str) -> tuple[str, str]:
    """'<url> :: <check>' -> (url, check); no check = any 200."""
    url, _, check = str(s).partition("::")
    return url.strip(), check.strip()


def check_url(url: str, check: str, fetch=_fetch) -> str | None:
    """None when fine, else a short reason."""
    code, body = fetch(url)
    if code != 200:
        return f"HTTP {code or body}"
    if check == "json:version":
        try:
            v = json.loads(body).get("version")
        except (ValueError, AttributeError):
            return "200 but not JSON"
        return None if isinstance(v, str) and re.match(r"^\d+\.\d+\.\d+", v) else "200 but no version"
    if check and check.lower() not in body.lower():
        return f"200 but no '{check}' in the page"
    return None


def sitewatch(root: Path, cfg: dict, *, fetch=_fetch, sleep=time.sleep, now: float | None = None) -> dict:
    """One pass. Returns {url: reason} of the confirmed failures."""
    targets = [parse_target(t) for t in (k(cfg, "site_urls", []) or []) if str(t).strip()]
    if not targets:
        return {}
    now = time.time() if now is None else now
    fails = {u: why for u, c in targets if (why := check_url(u, c, fetch))}
    if fails:
        sleep(float(k(cfg, "site_retry_sec", 20)))
        checks = dict(targets)
        fails = {u: why for u in fails if (why := check_url(u, checks[u], fetch))}
    key = sorted(fails)
    repost = int(k(cfg, "site_repost_min", 120)) * 60
    retry = float(k(cfg, "site_retry_sec", 20))

    def run(st: dict) -> None:
        if fails:
            if not st.get("failing"):
                st["since"] = now
            if key != st.get("failing") or now - float(st.get("posted", 0)) >= repost:
                lines = "\n".join(f"- {u} → {why}" for u, why in sorted(fails.items()))
                since = time.strftime("%H:%M", time.localtime(st.get("since", now)))
                post(root, cfg, "sitewatch", f"Site watch: failing since {since} (checked twice, {retry:g} s apart):\n"
                     f"{lines}\nRe-posted every {repost // 60} min while it lasts.", ["assistant", "lead"], urgent=True)
                st["posted"] = now
            st["failing"] = key
        elif st.get("failing"):
            post(root, cfg, "sitewatch", f"Site watch: recovered, all watched URLs answer again ({len(targets)} "
                                         f"checked). Was failing: {', '.join(st['failing'])}.", ["assistant", "lead"])
            st.clear()
    _update(root, "sitewatch", run)
    log(root, "sitewatch", "FAIL " + " ".join(key) if fails else "ok")
    return fails


# ================================================================ crash recovery

def claude_count(proc: str = "/proc") -> int:
    """Processes named exactly `claude` (what `pgrep -xc claude` counts)."""
    if not os.path.isdir(proc):
        try:
            r = subprocess.run(["ps", "-A", "-o", "comm="], capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            return 0
        return sum(os.path.basename(line.strip()) == "claude" for line in r.stdout.splitlines())
    n = 0
    for p in filter(str.isdigit, os.listdir(proc)):
        try:
            if Path(proc, p, "comm").read_text().strip() == "claude":
                n += 1
        except OSError:
            pass
    return n


def session_key() -> str:
    """The desktop session (gnome-shell's pid) if there is one, else this boot."""
    try:
        r = subprocess.run(["pgrep", "-xo", "gnome-shell"], capture_output=True, text=True, timeout=5)
        if r.stdout.strip():
            return r.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        return "boot-" + Path("/proc/sys/kernel/random/boot_id").read_text()[:8]
    except OSError:
        return "boot-?"


def _run_cmd(cmd: str, root: Path, timeout: int) -> bool:
    try:
        return subprocess.run(cmd, shell=True, cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=timeout, start_new_session=True).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def recover(root: Path, cfg: dict, *, dry_run: bool = False, chats: int | None = None, key: str | None = None,
            now: float | None = None, run_cmd=_run_cmd, sleep=time.sleep) -> str:
    """One pass. Returns what it did ("" = nothing to do)."""
    n = claude_count() if chats is None else chats
    if not dry_run and n > 0:
        return ""
    key = key or session_key()
    now = time.time() if now is None else now
    tries, gap = int(k(cfg, "recover_tries", 3)), int(k(cfg, "recover_gap_min", 9)) * 60
    cmd = str(k(cfg, "recover_command", "") or "").strip() or \
        f"{shlex.quote(sys.executable)} -m agentrykit up"
    after = str(k(cfg, "recover_after_command", "") or "").strip()
    settle = float(k(cfg, "recover_settle_sec", 20))
    ts = time.strftime("%H:%M", time.localtime(now))
    if dry_run:
        return (f"would run: {cmd}" + (f"; then after {settle:g} s: {after}" if after else "")
                + f" (session {key}; {n} claude chats running now)")
    st = _load(root).get("recover", {})
    if st.get("done") == key:
        return ""
    count = int(st.get("tries", 0)) if st.get("key") == key else 0
    last = float(st.get("last", 0)) if st.get("key") == key else 0.0
    if count >= tries or (count > 0 and now - last < gap):
        return ""

    def mark(**kv):
        _update(root, "recover", lambda p: (p.clear(), p.update(kv)))
    mark(key=key, tries=count + 1, last=now)
    log(root, "recover", f"no Claude chat is running (session {key}, try {count + 1}): running {cmd}")
    if not run_cmd(cmd, root, 300):
        log(root, "recover", f"the start command failed (try {count + 1} of {tries})")
        if count + 1 >= tries:
            post(root, cfg, "recover", f"**Crash recovery ({ts}): the team would not start after {tries} tries.** "
                 f"No Claude chat is running. Open a terminal and run `ak up`; the log is {wd_dir(root) / 'recover.log'}.",
                 ["all"])
        return "start failed"
    ok = True
    if after:
        sleep(settle)       # a team that was just started is still launching its top chats: don't count them dead
        ok = run_cmd(after, root, 600)
        if not ok:
            log(root, "recover", "the after command failed or timed out")
    mark(key=key, tries=count + 1, last=now, done=key)
    post(root, cfg, "recover", f"**Crash recovery ({ts}):** no Claude chat was running (the machine or the desktop "
         f"restarted). Ran `{cmd}`" + (f" and `{after}`" + ("" if ok else " (it did not finish)") if after else "")
         + f". Log: {wd_dir(root) / 'recover.log'}.", ["all"])
    log(root, "recover", f"recovered (after: {'ok' if ok else 'failed'})")
    return "recovered"


# ================================================================ idle watch

def _live(pid) -> bool:
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError, TypeError):
        return False


def _descendants(pid: int) -> list[int]:
    """Live descendants of `pid`."""
    kids: dict[int, list[int]] = {}
    for p, ppid in procfs.parents().items():
        kids.setdefault(ppid, []).append(p)
    out, todo = [], [int(pid)]
    while todo:
        for c in kids.get(todo.pop(), []):
            out.append(c)
            todo.append(c)
    return out


def _cpu_ticks(pids: list[int]) -> int:
    """utime + stime of `pids` (clock ticks; gone ones count 0)."""
    n = 0
    for p in pids:
        try:
            f = procfs.text(p, "stat").rsplit(")", 1)[1].split()
            n += int(f[11]) + int(f[12])
        except (OSError, ValueError, IndexError):
            continue
    return n


def gate_holder_busy(root: Path, holder: dict, *, quiet_s: float, cpu: dict | None = None) -> bool:
    """A gate slot holder is working while it has live child processes (the gate's tests) or a gate log
    written since it took the slot grew within `quiet_s`; or it is queued for one of the machine's gates
    (`[home] max_gates` taken by other projects): waiting its turn, not stuck. With `cpu` (kept between
    calls, pid -> CPU ticks) live children count only while their process tree used CPU since the last call (the
    first look counts), so a hung tree that writes nothing is not working."""
    try:
        pid = int(holder.get("pid", 0))
    except (TypeError, ValueError):
        return False
    kids = _descendants(pid) if pid > 0 else []
    if kids and cpu is None:
        return True
    if kids:
        ticks, last = _cpu_ticks([pid, *kids]), cpu.get(str(pid))
        cpu[str(pid)] = ticks
        if last is None or ticks > last:
            return True
    if pid > 0:
        from agentrykit import slots
        if any(int(w.get("pid") or 0) == pid for w in slots.machine_status()["waiting"]):
            return True
    real = time.time()
    since = float(holder.get("since_epoch") or real - float(holder.get("held_sec", 0)))
    mtimes = []
    for f in (state_dir(root) / "logs").glob("gate-*.log"):
        try:
            mtimes.append(f.stat().st_mtime)
        except OSError:
            continue
    fresh = [m for m in mtimes if m >= since - 5]
    return bool(fresh) and awake(max(fresh), real) < quiet_s     # a suspend is not a quiet log


def idle_findings(root: Path, cfg: dict, st: dict, *, now: float, slots_st: dict | None = None,
                  tickets: list[dict] | None = None, events: list[dict] | None = None,
                  gate_running: bool | None = None, startable=None, running=None,
                  shipped: set[str] | None = None, main_at: float | None = None,
                  caps: dict[str, int] | None = None, live_panes: set[str] | None = None,
                  gate_busy=None, paused: bool | None = None,
                  skips: dict[str, str] | None = None) -> list[tuple[str, str]]:
    """[(key, text)] of the stuck conditions now. `st` keeps the UNDER timers. Inputs are injectable for tests."""
    msgs: list[tuple[str, str]] = []
    if paused is None:
        paused = _paused(root)
    if paused:
        st.pop("under", None)   # a paused project starts nothing on purpose: not stuck; UNDER waits anew after
        return msgs

    def age(t: float) -> float:     # time since t, without the time the machine slept
        return awake(t, now)
    # QUEUE
    if slots_st is None:
        from agentrykit import slots
        slots_st = slots.status(root, cfg)
    wait_s, hold_s = int(k(cfg, "idle_queue_wait_min", 30)) * 60, int(k(cfg, "idle_hold_min", 45)) * 60
    for kind, s in (slots_st or {}).items():
        waiting = s.get("waiting") or []
        if not waiting:
            continue
        head = max(waiting, key=lambda w: w.get("waited_sec", 0))
        holders = [h for h in s.get("holders", []) if _live(h.get("pid"))]
        held = max((h.get("held_sec", 0) for h in holders), default=0)
        if kind == "gate" and held >= hold_s:
            # a gate holder is judged by its work, not slot age: live test processes or a growing gate log
            busy = gate_busy or (lambda h: gate_holder_busy(root, h, quiet_s=hold_s))
            held = max((h.get("held_sec", 0) for h in holders if not busy(h)), default=0)
        if head.get("waited_sec", 0) >= wait_s and _live(head.get("pid")) and (not holders or held >= hold_s):
            hold = "; ".join(f"slot {h.get('slot')} held by pid {h.get('pid')} {h.get('held_sec', 0) // 60}m "
                             f"({str(h.get('label', ''))[:70]})" for h in holders) or "no holder"
            msgs.append((f"QUEUE-{kind}", f"the {kind} queue's oldest job (pid {head.get('pid')}, "
                         f"{str(head.get('label', ''))[:70]}) has waited {head.get('waited_sec', 0) // 60} min; "
                         f"{len(waiting)} waiting; {hold}. Free the slot (stale? long chain?) or put the most "
                         "valuable job first."))
    # board
    if tickets is None:
        from agentrykit import board as B
        tickets = B.board_for(root, cfg).all()
    devwork = [t for t in tickets if t.get("role") == "developer" and t.get("status") in ("in-progress", "review")]
    # merges frozen on purpose (an RC) is not stuck work. Only tickets the freeze's allow-list lets through
    # can still merge; the rest are said once per freeze, not hourly. Parked tickets are not in devwork already.
    from agentrykit import merge as _M
    from agentrykit._ccommon import BRANCH_PREFIX
    freeze_why = _M.is_frozen(root)
    if freeze_why is None:
        st.pop("frozen_told", None)
    else:
        held = [t for t in devwork if _M.is_frozen(root, BRANCH_PREFIX + str(t.get("id"))) is not None]
        devwork = [t for t in devwork if t not in held]
        if held and st.get("frozen_told") != freeze_why:
            msgs.append(("FROZEN", f"frozen: {freeze_why}. {len(held)} developer tickets wait for it to lift, so "
                         "the no-merge alert is quiet until then (said once per freeze)."))
    # NOMERGE / GATEFAIL from events
    events = read_events(root) if events is None else events
    from agentrykit._ccommon import parse_ts

    def epoch(e):
        return parse_ts(str(e.get("ts") or e.get("at") or "")).timestamp()
    merges = [e for e in events if e.get("kind") in ("merge", "merged")]
    last_merge = epoch(merges[-1]) if merges else None
    if gate_running is None:
        # merges queued for the gate slot are progress too (the gate sets the pace, nothing is stuck)
        g_st = (slots_st or {}).get("gate", {})
        gate_running = (bool(g_st.get("holders")) or any(_live(w.get("pid")) for w in g_st.get("waiting") or [])
                        or _gate_open(events))
    nm = float(k(cfg, "idle_no_merge_hours", 2)) * 3600
    worker_busy = False
    if devwork and last_merge is not None and age(last_merge) >= nm and not gate_running:
        # a project that lands work outside `ak merge` (squash trains) leaves no merge event; main moving
        # is a merge too, and a review ticket whose work is already on main is not waiting on the gate.
        if main_at is None:
            main_at = _main_moved_at(root, cfg)
        last_merge = max(last_merge, main_at or 0)
        rev = [t for t in devwork if t.get("status") == "review"]
        if rev:
            if shipped is None:
                try:
                    from agentrykit import dispatch as D
                    shipped = D.shipped_reviews(root, cfg, rev)
                except Exception:  # noqa: BLE001 - can't tell: count them, as before
                    shipped = set()
            devwork = [t for t in devwork if t.get("id") not in shipped]
    since = last_merge
    if devwork and last_merge is not None and age(last_merge) >= nm and not gate_running:
        # an empty queue is not stuck work. Count from when the oldest open ticket was claimed, and stay
        # quiet while that ticket's chat is live and has updated within the threshold.
        def ts_of(v):
            try:
                return parse_ts(str(v)).timestamp() if v else None
            except (TypeError, ValueError):
                return None
        claimed = [(ts_of((t.get("claim") or {}).get("at")), t) for t in devwork]
        claimed = [(at, t) for at, t in claimed if at is not None]
        if claimed:
            first_at, first = min(claimed, key=lambda c: c[0])
            since = max(last_merge, first_at)
            pane = (first.get("claim") or {}).get("pane")
            if pane and age(since) >= nm:
                if live_panes is None:
                    try:
                        from agentrykit import launch as L
                        live_panes = L.live_panes(cfg)
                    except Exception:  # noqa: BLE001 - can't tell: treat it as not live
                        live_panes = None
                upd = ts_of(first.get("updated"))
                worker_busy = pane in (live_panes or set()) and upd is not None and age(upd) < nm
    if devwork and since is not None and age(since) >= nm and not gate_running and not worker_busy:
        msgs.append(("NOMERGE", f"no merge to main for {int(age(since) // 60)} min while {len(devwork)} "
                     "developer tickets are in progress/review. What is the gate waiting on?"))
    # the newest gate result: merged (passed), gate_failed, or gate.end with ok
    gates = [e for e in events if e.get("kind") in ("gate.end", "gate_failed", "merged", "merge")]
    if gates and gates[-1].get("kind") in ("gate.end", "gate_failed") and not gates[-1].get("ok"):
        g = gates[-1]
        ga = age(epoch(g))
        lo, hi = int(k(cfg, "idle_gate_fail_min", 10)) * 60, float(k(cfg, "idle_gate_fail_max_hours", 6)) * 3600
        if lo <= ga < hi and (last_merge or 0) < epoch(g) and not gate_running:
            who = ", ".join(g.get("tickets") or []) or str(g.get("branch") or "?")
            msgs.append(("GATEFAIL", f"the gate for {who} ended FAILED {int(ga // 60)} min ago, no gate is running and "
                         "nothing has merged since: nothing re-queued it. → ak merge --log"))
    # UNDER
    skip = set(k(cfg, "idle_roles_skip", ["assistant", "lead"]) or [])
    under = int(k(cfg, "idle_under_min", 15)) * 60
    queued: dict[str, int] = {}
    for t in tickets:
        if t.get("status") in ("triaged", "new") and (t.get("owner") or "-") == "-" and t.get("role") not in skip:
            queued[t["role"]] = queued.get(t["role"], 0) + 1
    timers = st.setdefault("under", {})
    if queued and (startable is None or running is None):
        startable, running, view_caps, view_skips = _dispatch_view(root, cfg)
        if caps is None:
            caps = view_caps
        if skips is None:
            skips = view_skips
    progress_s = int(k(cfg, "idle_under_progress_min", 60)) * 60
    for role in sorted(set(queued) | set(timers)):
        q = queued.get(role, 0)
        if q and role in (startable or set()):
            q = 0           # dispatch can start it: not stuck
        # the cap dispatch applies now (review backlog, gate throughput), not the configured one
        cap = (caps or {}).get(role)
        if cap is None:
            cap = int(cfg_get(cfg, f"roles.{role}.cap", 1) or 1)
        run_n = (running or {}).get(role, 0)
        if q and _role_gated(cfg, role) and gate_running:
            q = 0           # the gate is the bottleneck, not dispatch
        if q and _recent_progress(tickets, role, now, progress_s):
            q = 0           # its tickets reach review: work moves
        if q and run_n < cap:
            since = float(timers.setdefault(role, now))
            if age(since) >= under:
                why = (skips or {}).get(role)      # dispatch's own reason, when it gives one
                msgs.append((f"UNDER-{role}", f"{role}: {q} ticket(s) queued but only {run_n} of {cap} running for "
                             f"{int(under // 60)}+ min. "
                             + (f"dispatch skips it: {why}" if why else
                                "Is dispatch skipping it (limits, usage, the role's chat stuck?)")))
        else:
            timers.pop(role, None)
    return msgs


def _gate_open(events: list[dict]) -> bool:
    """The newest gate event is a gate.start with no end, merge or failure after it: a gate is running."""
    g = [e for e in events if e.get("kind") in ("gate.start", "gate.end", "gate_failed", "merged", "merge")]
    return bool(g) and g[-1].get("kind") == "gate.start"


def _main_moved_at(root: Path, cfg: dict) -> float | None:
    """When the main branch's tip was committed (unix time); None without git."""
    main = str((cfg.get("project") or {}).get("main_branch") or "main")
    try:
        r = subprocess.run(["git", "-C", str(root), "log", "-1", "--format=%ct", main],
                           capture_output=True, text=True, timeout=10)
        return float(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip() else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _role_gated(cfg: dict, role: str) -> bool:
    from agentrykit import dispatch as D
    return D.is_gated(cfg, role)


def _recent_progress(tickets: list[dict], role: str, now: float, window_s: float) -> bool:
    """A ticket of `role` moved to review or done within window_s."""
    from agentrykit import dispatch as D
    for t in tickets:
        if t.get("role") != role:
            continue
        try:
            at = D._status_time(t, ("review", "done"))
        except (TypeError, ValueError):
            continue
        if at is not None and 0 <= now - at.timestamp() <= window_s:
            return True
    return False


def _paused(root: Path) -> bool:
    """The project is paused, read as dispatch reads it (its registry row)."""
    from agentrykit import dispatch as D
    me = D._registered(root)
    return bool(me is not None and me.paused)


def _dispatch_view(root: Path, cfg: dict) -> tuple[set[str], dict[str, int], dict[str, int], dict[str, str]]:
    """(roles dispatch would start now, running chats per role, the cap dispatch applies per role, the first skip
    reason per role) from a dry decide()."""
    try:
        from agentrykit import board as B
        from agentrykit import dispatch as D
        inp = D.gather(root, cfg, B.kit_state_dir(root, cfg))
        acts = D.decide(inp)
        starts = {a.role for a in acts if a.act == "start"}
        skips: dict[str, str] = {}
        for a in acts:
            if a.act == "skip" and a.reason:
                skips.setdefault(a.role, a.reason)
        running: dict[str, int] = {}
        for r in inp.running:
            running[r.role] = running.get(r.role, 0) + 1
        caps = {role: D.role_cap(cfg, role, inp)[0] for role in (cfg.get("roles") or {})}
        return starts, running, caps, skips
    except Exception:  # noqa: BLE001 - can't tell: claim nothing is stuck
        return set(), {}, {}, {}


def idlewatch(root: Path, cfg: dict, *, now: float | None = None, dry_run: bool = False, **inputs) -> str:
    """One pass. Returns the post's body ("" = nothing new to say)."""
    now = time.time() if now is None else now
    from agentrykit import loginguard as LG
    repost = int(k(cfg, "idle_repost_min", 60)) * 60

    def run(st: dict) -> str:
        if LG.quiet(cfg, now):                  # no login answers; the owner was told that once
            st.pop("under", None)
            return ""
        msgs = idle_findings(root, cfg, st, now=now, **inputs)
        last = st.setdefault("last", {})
        if any(key == "FROZEN" for key, _ in msgs):
            last.pop("FROZEN", None)            # a new freeze is always news
        # one post per pass. A finding not posted within idle_repost_min posts them all, and they share
        # that time, so NOMERGE and UNDER no longer come in pairs on their own timers.
        if not any(key not in last or now - float(last[key]) >= repost for key, _ in msgs):
            return ""
        body = ""
        for key, txt in msgs:
            if not dry_run:
                last[key] = now
                if key == "FROZEN":
                    from agentrykit import merge as _M
                    st["frozen_told"] = _M.is_frozen(root)
            body += f"- **{key}**: {txt}\n"
        return body
    body = _update(root, "idlewatch", run)
    if body and not dry_run:
        post(root, cfg, "idlewatch", f"**Work is stuck** (idle watch):\n{body}", ["lead"])
        log(root, "idlewatch", " ".join(re.findall(r"\*\*([A-Z][\w-]*)\*\*", body)))
    return body


# ================================================================ usage history

def history_path(root: Path) -> Path:
    return wd_dir(root) / "usage-history.jsonl"


def usage(root: Path, cfg: dict, *, at: _dt.datetime | None = None, read=None) -> dict | None:
    """Append one row {at, source, windows} of the login's usage; None when nothing reports usage."""
    at = at or _dt.datetime.now().astimezone()
    if read is None:
        from agentrykit import capacity as CAP
        u = CAP.usage(root, cfg, at)
        data = u.to_json() if u is not None else None
    else:
        data = read()
    if not data:
        return None
    row = {"at": at.isoformat(timespec="minutes"), **data}
    with file_lock(history_path(root).with_suffix(".lock")):
        with history_path(root).open("a") as fh:
            fh.write(json.dumps(row, sort_keys=True) + "\n")
    return row


def history(root: Path, n: int = 20) -> list[dict]:
    try:
        lines = history_path(root).read_text().splitlines()[-n:]
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def history_lines(rows: list[dict]) -> list[str]:
    return [f"{r.get('at', '?')}  " + "  ".join(f"{w.get('name')} {float(w.get('used_pct', 0)):.0f}%"
                                               for w in r.get("windows") or []) + f"  ({r.get('source') or '?'})"
            for r in rows]


# ================================================================ schedule

def enabled(cfg: dict, name: str) -> bool:
    if cfg_get(cfg, "watchdogs.enabled", True) is False:
        return False
    sw = _SCHED[name][0]
    if not sw:
        return bool(k(cfg, "site_urls", []))
    return bool(k(cfg, sw, name not in ("recover",)))


def every_sec(cfg: dict, name: str) -> float:
    _sw, key, unit = _SCHED[name]
    default = {"memguard": 20, "renderer": 60, "sitewatch": 5, "recover": 3, "idlewatch": 5, "usage": 10}[name]
    return float(k(cfg, key, default)) * unit


def run_one(root: Path, cfg: dict, name: str, dry_run: bool = False):
    if name == "memguard":
        return memguard(root, cfg)
    if name == "renderer":
        if dry_run:
            cfg = json.loads(json.dumps(cfg))
            cfg.setdefault("watchdogs", {})["renderer_live_after"] = 0
        return renderer(root, cfg)
    if name == "sitewatch":
        return sitewatch(root, cfg)
    if name == "recover":
        return recover(root, cfg, dry_run=dry_run)
    if name == "idlewatch":
        return idlewatch(root, cfg, dry_run=dry_run)
    if name == "usage":
        return usage(root, cfg)
    raise ValueError(f"no watchdog {name!r}; one of {', '.join(NAMES)}")


_bg: dict[str, subprocess.Popen] = {}


def run_due(root: Path, cfg: dict, *, now: float | None = None, spawn=None) -> list[str]:
    """Run every watchdog that is due (the watcher calls this every second). Fast ones run here; slow ones
    (BACKGROUND) start as `ak watchdog run <name>` and are not started again while the last one runs."""
    now = time.time() if now is None else now
    st = _load(root)
    ran: list[str] = []
    for name in NAMES:
        if not enabled(cfg, name):
            continue
        if now - float((st.get("_runs") or {}).get(name, 0)) < every_sec(cfg, name):
            continue
        if name in BACKGROUND:
            p = _bg.get(name)
            if p is not None and p.poll() is None:
                continue
        _update(root, "_runs", lambda r, n=name: r.__setitem__(n, now))
        ran.append(name)
        try:
            if name in BACKGROUND:
                _bg[name] = (spawn or _spawn)(root, name)
            else:
                run_one(root, cfg, name)
        except Exception as e:  # noqa: BLE001 - one broken watchdog must not stop the others
            log(root, name, f"error: {type(e).__name__}: {e}")
    return ran


def _spawn(root: Path, name: str) -> subprocess.Popen:
    from agentrykit.watcher import _kit_path
    out = (wd_dir(root) / f"{name}.out").open("a")
    return subprocess.Popen([sys.executable, "-m", "agentrykit", "watchdog", "run", name], cwd=root,
                            env=dict(os.environ, PYTHONPATH=_kit_path()), stdin=subprocess.DEVNULL,
                            stdout=out, stderr=out, start_new_session=True)


# ================================================================ status (CLI and the cockpit)

def status_lines(root: Path, cfg: dict) -> list[str]:
    st = _load(root)
    runs = st.get("_runs") or {}
    lines = []
    for name in NAMES:
        on = enabled(cfg, name)
        last = runs.get(name)
        when = time.strftime("%H:%M:%S", time.localtime(last)) if last else "never"
        extra = ""
        if name == "renderer":
            la = int(k(cfg, "renderer_live_after", 0) or 0)
            extra = f", {'LIVE' if la and time.time() >= la else 'dry'}, limit {float(k(cfg, 'renderer_gb', 6)):g} GB"
        elif name == "memguard":
            try:
                p = json.loads((machine_dir() / "memguard.json").read_text())
            except (OSError, ValueError):
                p = {}
            extra = (f", warn {float(k(cfg, 'mem_warn_gb', 8)):g} / crit {float(k(cfg, 'mem_crit_gb', 5)):g} GB"
                     + (", MEMORY ALARM" if p.get("alarm") else "") + (", DISK ALARM" if p.get("dalarm") else ""))
        elif name == "sitewatch":
            p = st.get("sitewatch", {})
            extra = f", {len(k(cfg, 'site_urls', []) or [])} urls" + (f", FAILING {len(p['failing'])}" if p.get("failing") else "")
        elif name == "usage":
            extra = f", {len(history(root, 10**6))} rows"
        lines.append(f"{name:9} {'on ' if on else 'off'}  every {int(every_sec(cfg, name))} s, last {when}{extra}"
                     f"  ({TITLES[name]})")
    return lines


def open_screen(root: Path | None, out=None) -> int:
    """The cockpit's watchdog view: status, then a key to run one now, see a log or the usage history."""
    from agentrykit._ccommon import load_config
    if root is None:
        print("Watchdogs: open a project first.")
        return 1
    while True:
        cfg = load_config(root)
        print("\nWatchdogs (thresholds: Settings > Watchdogs)\n")
        for i, line in enumerate(status_lines(root, cfg), 1):
            print(f"  {i}  {line}")
        print("\n  1-6 run one now (renderer and recover as a dry run)   l log   h usage history   q back")
        try:
            c = input("> ").strip().lower()
        except EOFError:
            return 0
        if c in ("q", ""):
            return 0
        if c.isdigit() and 1 <= int(c) <= len(NAMES):
            name = NAMES[int(c) - 1]
            try:
                res = run_one(root, cfg, name, dry_run=name in ("renderer", "recover"))
                print(f"{name}: {res if res not in (None, '', [], {}) else 'nothing to report'}")
            except Exception as e:  # noqa: BLE001
                print(f"{name}: {type(e).__name__}: {e}")
        elif c == "l":
            n = input(f"which ({', '.join(NAMES)})? ").strip()
            f = wd_dir(root) / f"{n}.log"
            print("\n".join(f.read_text().splitlines()[-30:]) if f.is_file() else "(no log yet)")
        elif c == "h":
            print("\n".join(history_lines(history(root, 30))) or "(no usage rows yet)")


# ================================================================ CLI

def _cmd(a) -> int:
    from agentrykit._ccommon import load_config, repo_root
    root = repo_root()
    cfg = load_config(root)
    if a.wd_cmd == "status":
        print("\n".join(status_lines(root, cfg)))
        return 0
    if a.wd_cmd == "history":
        print("\n".join(history_lines(history(root, a.n))) or "(no usage rows yet)")
        return 0
    if a.wd_cmd == "run":
        res = run_one(root, cfg, a.name, dry_run=a.dry_run)
        if res not in (None, "", [], {}):
            print(res if isinstance(res, str) else json.dumps(res, indent=1))
        return 0
    return 2


def register(sub) -> None:
    p = sub.add_parser("watchdog", help="memory/disk guard, renderer guard, site watch, crash recovery, idle watch, usage history")
    s = p.add_subparsers(dest="wd_cmd", required=True)
    s.add_parser("status", help="each watchdog: on/off, schedule, last run, alarms")
    r = s.add_parser("run", help="run one watchdog now")
    r.add_argument("name", choices=NAMES)
    r.add_argument("--dry-run", action="store_true", help="renderer: never stop; recover: say what it would do; idlewatch: print, no post")
    h = s.add_parser("history", help="the usage history's last rows")
    h.add_argument("-n", type=int, default=20)
    p.set_defaults(func=_cmd)
