"""`ak slot run --kind gate|heavy|browser|emulator -- <cmd>`: bounded slots for expensive work.

A wrapper, not a check: it waits its turn in a priority queue, takes a slot, runs the
command in its own process group, and frees the slot when the command exits. Slots are
flock()ed files, so a crashed holder frees its slot by dying; no stale-lock cleanup, no
pgrep. On exit, timeout or Ctrl-C it signals only its own process group.

Rules on top of the per-kind count (`limits.<kind>_slots`):
- kind exclusion: `limits.kind_exclusions = ["gate+browser"]` = never a browser beside a gate (both ways);
- RAM floor: a kind in `limits.mem_floor_kinds` waits for `limits.mem_floor_gb` free, or for
  `limits.mem_floor_next_gb` when another floored job already holds a slot (the second job needs more);
- hold limit: past `limits.<kind>_max_hold_min` the holder is warned (event `slot_overdue`), and stopped
  `limits.hold_grace_min` later, unless its pid is on the spare list (`ak slot spare <pid>`);
- gate yields: a gate waiter lets queued jobs of the kinds in `limits.gate_yields_to` (say ["browser"]) start
  first, for at most `limits.gate_yield_max_min`, so back-to-back gates never starve the browser queue;
- lanes: the command gets AK_SLOT_KIND, AK_SLOT_INDEX (0..n-1) and AK_SLOT_PORT_OFFSET
  (index x `limits.slot_port_step`), so two browser jobs can each run their servers on their own ports;
- gate nice: while a gate runs, other kinds' jobs are pushed to `limits.nice_during_gate` (never back up);
- second gate: with `limits.gate_slots` > 1, a gate that would run beside another gate of this project also waits
  for `second_gate_floor` free RAM (the heavy-job floor), so two gates of one project run only when memory allows;
- machine gates: a gate command (ak merge's, any project) also takes one of the machine's `[home] max_gates`
  slots (default 2, in the home state dir), so gates of every project together run at most that many at once.
  Waiting there is queue time, never gate time. `ak slot status` shows them. Under load (the 1-minute load average
  over the core count) only 1 machine gate runs at once, and waiters take turns by ticket priority (P0 first), then
  arrival; `_home/overview.json` lists the queue ("gates").
- one heavy run: with `[home] one_heavy_run = 1` that limit is 1, and heavy jobs (`ak slot run`) and main
  checks that run here take the same machine slot, before their project's own slot. A job started by a holder's
  command runs inside its slot. A waiter that could not start (memory floor, its project's slot) is passed
  over until it can. Order: P0, then a main check that waited 2 hours, then the nearest deadline
  (`ak slot deadline`), then priority, then arrival.
- gate first: the gate command runs with AK_GATE=1, so a slot its script asks for (say `ak slot run -- npm test`,
  a heavy one) queues ahead of every waiter that is not a gate's, and gets that kind's next free slot.

Exit code: the command's, 124 on max-hold timeout, 125 if no slot within --wait-max.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from agentrykit import dayrules, nightly, procfs

from agentrykit._ccommon import (cfg_get, file_lock, iso, load_config, log_event, mem_available_gb,
                                 repo_root, state_dir)
from agentrykit.sleepclock import awake

KINDS = ("gate", "heavy", "browser", "emulator")
IN_LINE = ("heavy", "browser")      # job kinds that take a place in the machine's line
POLL = 0.25


def _wait_a_bit(start: float) -> None:
    """Between two looks at the queue: quick at first, once a second for a job that waits longer (each look reads
    the queue's files, and several jobs wait for minutes), every two after a minute (20 waited at once)."""
    waited = time.monotonic() - start
    time.sleep(POLL if waited < 10 else max(POLL, 1.0 if waited < 60 else 2.0))




class NoSlot(TimeoutError):
    pass


class HandedOff(Exception):
    """A waiter's `handoff` answered for it while it queued (another holder did its work): `value` is the answer."""

    def __init__(self, value):
        super().__init__(value)
        self.value = value


WAIT = object()   # a `handoff` answer: someone is doing this waiter's work now; wait on, past --wait-max too


def slot_count(cfg: dict, kind: str) -> int:
    return max(1, int(cfg_get(cfg, f"limits.{kind}_slots", 1) or 1))


def max_hold_sec(cfg: dict, kind: str) -> float | None:
    m = cfg_get(cfg, f"limits.{kind}_max_hold_min", 0) or 0
    return float(m) * 60 if m else None


def exclusions(cfg: dict, kind: str) -> set[str]:
    """Kinds that may not hold a slot while `kind` does (pairs are symmetric; "a+a" is meaningless)."""
    out = set()
    for pair in cfg_get(cfg, "limits.kind_exclusions", []) or []:
        a, _, b = str(pair).partition("+")
        a, b = a.strip(), b.strip()
        if a == kind and b and b != kind:
            out.add(b)
        elif b == kind and a and a != kind:
            out.add(a)
    return out


def mem_floor(cfg: dict, kind: str, busy: int) -> float:
    """The free RAM `kind` needs to start when `busy` floored jobs already hold slots (0 = no floor)."""
    kinds = cfg_get(cfg, "limits.mem_floor_kinds", ["heavy"]) or []
    if kind not in kinds:
        return 0.0
    first = float(cfg_get(cfg, "limits.mem_floor_gb", 0) or 0)
    nxt = float(cfg_get(cfg, "limits.mem_floor_next_gb", 0) or 0)
    return max(first, nxt) if busy and nxt else first


def second_gate_floor(cfg: dict) -> float:
    """Free RAM a project's second gate needs while its first one runs: the heavy-job floor,
    limits.mem_floor_gb, or limits.mem_floor_next_gb when that is higher."""
    first = float(cfg_get(cfg, "limits.mem_floor_gb", 0) or 0)
    return max(first, float(cfg_get(cfg, "limits.mem_floor_next_gb", 0) or 0))


def waiting_count(root: Path, kinds) -> int:
    """Live waiters queued for any of `kinds`."""
    return sum(len(_queue_entries(_kind_dir(root, k) / "queue")) for k in kinds if k in KINDS)


def yield_kinds(cfg: dict, kind: str) -> list[str]:
    if kind != "gate":
        return []
    return [k for k in (cfg_get(cfg, "limits.gate_yields_to", []) or []) if k in KINDS and k != "gate"]


def slot_env(cfg: dict, kind: str, idx: int) -> dict:
    """What a slot's command is told: its kind, its lane index, and the port offset of that lane."""
    step = int(cfg_get(cfg, "limits.slot_port_step", 0) or 0)
    return {"AK_SLOT_KIND": kind, "AK_SLOT_INDEX": str(idx), "AK_SLOT_PORT_OFFSET": str(idx * step)}


def nice_others(root: Path, cfg: dict) -> list[int]:
    """While a gate runs: push the process groups of every other kind's slot job to `limits.nice_during_gate`.
    Only groups `ak slot run` started (their pgid is in the slot note); never lowers a nice value.
    Returns the groups changed."""
    n = int(cfg_get(cfg, "limits.nice_during_gate", 0) or 0)
    if n <= 0:
        return []
    done = []
    for kind in KINDS:
        if kind == "gate":
            continue
        for h in holders(root, kind):
            pg = int(h.get("pgid", 0) or 0)
            if pg <= 1 or pg == os.getpgid(0):
                continue
            try:
                if os.getpriority(os.PRIO_PGRP, pg) >= n:
                    continue
                os.setpriority(os.PRIO_PGRP, pg, n)
                done.append(pg)
            except OSError:
                continue
    if done:
        log_event(root, "slot_reniced", pgids=done, nice=n)
    return done


SHELLS = {"sh", "bash", "dash", "zsh", "fish"}


def _procs() -> dict[int, dict]:
    """This user's processes from /proc: pid -> ppid, comm, cmd, ticket (AGENTRYKIT_TICKET), nice. {} without /proc."""
    out = {}
    uid = os.getuid()
    for d in Path("/proc").iterdir() if Path("/proc/self/stat").exists() else ():
        if not d.name.isdigit():
            continue
        try:
            if d.stat().st_uid != uid:
                continue
            stat = (d / "stat").read_text()
            comm = stat[stat.index("(") + 1:stat.rindex(")")]
            f = stat[stat.rindex(")") + 2:].split()
            env = (d / "environ").read_bytes().split(b"\0")
            cmd = (d / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="ignore")
        except (OSError, ValueError):
            continue
        ticket = next((kv.split(b"=", 1)[1].decode(errors="ignore") for kv in env
                       if kv.startswith(b"AGENTRYKIT_TICKET=")), "")
        out[int(d.name)] = {"ppid": int(f[1]), "comm": comm, "cmd": cmd, "ticket": ticket, "nice": int(f[16])}
    return out


def worker_builds(procs: dict[int, dict], n: int) -> list[int]:
    """Pids below nice `n` that a worker chat's Bash tool started: a claude with a ticket above, a shell between,
    no ak process on the way (a queued `ak merge` and its gate keep their priority). Never claude or a shell."""
    out = []
    for pid, p in procs.items():
        if p["nice"] >= n or p["comm"] in SHELLS or p["comm"] == "claude" or "agentrykit" in p["cmd"]:
            continue
        cur, shell, seen = p["ppid"], False, {pid}
        while cur in procs and cur not in seen:
            seen.add(cur)
            q = procs[cur]
            if "agentrykit" in q["cmd"]:
                break
            if q["comm"] == "claude":
                if q["ticket"] and shell:
                    out.append(pid)
                break
            shell = shell or q["comm"] in SHELLS
            cur = q["ppid"]
    return out


def _renice_all_threads(pid: int, n: int) -> None:
    """Linux renices one thread per call: every thread of the process, so a build's workers go too."""
    try:
        tids = [int(t) for t in os.listdir(f"/proc/{pid}/task")]
    except OSError:
        tids = [pid]
    for t in tids:
        with contextlib.suppress(OSError):
            if os.getpriority(os.PRIO_PROCESS, t) < n:
                os.setpriority(os.PRIO_PROCESS, t, n)


def nice_workers(root: Path, cfg: dict, *, renice=_renice_all_threads) -> list[int]:
    """While a gate runs: push workers' own builds and tests, on this machine and any project, to
    `limits.test_nice`, so the gate at `limits.gate_nice` runs ahead of them. Never lowers a nice value back."""
    n = int(cfg_get(cfg, "limits.test_nice", 15) or 0)
    if n <= 0:
        return []
    done = worker_builds(_procs(), n)
    for pid in done:
        renice(pid, n)
    if done:
        log_event(root, "worker_builds_reniced", pids=done, nice=n)
    return done


def spare_file(root: Path) -> Path:
    return state_dir(root) / "slots" / "spare"


def spared(root: Path) -> set[int]:
    """Pids whose overdue slot is never stopped (one per line; anything after the number is a comment)."""
    try:
        text = spare_file(root).read_text()
    except OSError:
        return set()
    out = set()
    for line in text.splitlines():
        head = line.strip().split(" ", 1)[0]
        if head.isdigit():
            out.add(int(head))
    return out


def set_spare(root: Path, pid: int, on: bool = True, note: str = "") -> bool:
    """Add or remove `pid` on the spare list. Returns whether it is spared now."""
    f = spare_file(root)
    f.parent.mkdir(parents=True, exist_ok=True)
    lines = [x for x in (f.read_text().splitlines() if f.exists() else [])
             if x.strip().split(" ", 1)[0] != str(pid)]
    if on:
        lines.append(f"{pid} {note}".rstrip())
    f.write_text("".join(x + "\n" for x in lines))
    log_event(root, "slot_spare" if on else "slot_unspare", pid=pid)
    return on


def _pid_alive(pid: int) -> bool:
    """A running process. A zombie (exited, not yet waited for by its parent) counts as dead, or a
    <defunct> merge keeps its place in the gate queue."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        return procfs.text(pid, "stat").rsplit(")", 1)[1].split()[0] != "Z"
    except (OSError, IndexError):
        return True                 # no /proc (not Linux): the signal check above is all there is


def gate_nice_over(root: Path, cfg: dict, procs: dict[int, dict] | None = None) -> list[dict]:
    """Processes of a running gate (under a gate slot holder) at a nice value above `limits.gate_nice`: the topmost
    of each such subtree, the one that reniced itself (say a gate script's own `renice 19`). [] when none."""
    limit = int(cfg_get(cfg, "limits.gate_nice", 10) or 0)
    hs = holders(root, "gate")
    if not hs:
        return []
    procs = _procs() if procs is None else procs
    out = []
    for h in hs:
        top = int(h.get("pid", 0) or 0)
        for pid, p in procs.items():
            if p["nice"] <= limit or procs.get(p["ppid"], {}).get("nice", limit) > limit:
                continue
            cur, seen = p["ppid"], {pid}
            while cur in procs and cur != top and cur not in seen:
                seen.add(cur)
                cur = procs[cur]["ppid"]
            if cur == top:
                out.append({"pid": pid, "nice": p["nice"], "cmd": p["cmd"].strip() or p["comm"],
                            "holder": top, "limit": limit})
    return out


def nice_over_line(o: dict) -> str:
    return (f"gate process pid {o['pid']} runs at nice {o['nice']}, above limits.gate_nice = {o['limit']} "
            f"(it reniced itself): {o['cmd'][:120]}")


def _kind_dir(root: Path, kind: str) -> Path:
    d = state_dir(root) / "slots" / kind
    (d / "queue").mkdir(parents=True, exist_ok=True)
    return d


def holders(root: Path, kind: str) -> list[dict]:
    """Live holders of `kind` (from the slot-*.json notes; a dead pid's note is ignored)."""
    return _holders(_kind_dir(root, kind))


def _holders(d: Path) -> list[dict]:
    out = []
    for info in sorted(d.glob("slot-*.json")):
        try:
            d = json.loads(info.read_text())
        except (OSError, ValueError):
            continue
        if _pid_alive(int(d.get("pid", 0))):
            d["slot"] = int(info.stem.split("-")[1])
            d["held_sec"] = round(awake(float(d.get("since_epoch", time.time()))))   # not asleep time
            out.append(d)
    return out


@contextlib.contextmanager
def _picking(root: Path):
    """One chooser at a time across kinds, so two excluded kinds never both look free and both start."""
    d = state_dir(root) / "slots"
    d.mkdir(parents=True, exist_ok=True)
    fd = os.open(d / ".pick", os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _rewrite(qfile: Path, entry: dict) -> None:
    """Whole or not at all: others read the queue meanwhile, and a half-written note would be a waiter passed over."""
    tmp = qfile.with_suffix(".tmp")
    tmp.write_text(json.dumps(entry))
    os.replace(tmp, qfile)


def _queue_entries(qdir: Path) -> list[tuple[tuple[bool, int], float, int, Path]]:
    """Live waiters sorted by (a gate's job first, then higher priority, then arrival). Dead ones are removed."""
    out = []
    for f in qdir.glob("*.q"):
        try:
            d = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        if not _pid_alive(int(d.get("pid", 0))):
            f.unlink(missing_ok=True)
            continue
        out.append(((not d.get("gate"), -int(d.get("priority", 0))), float(d.get("ts", 0)), int(d["pid"]), f))
    out.sort()
    return out


def queued(root: Path, kind: str) -> list[dict]:
    """The live waiters' notes for `kind`, in queue order (what acquire wrote, with any `extra`)."""
    out = []
    for _p, _ts, _pid, f in _queue_entries(_kind_dir(root, kind) / "queue"):
        try:
            out.append(json.loads(f.read_text()))
        except (OSError, ValueError):
            continue
    return out


@contextlib.contextmanager
def acquire(root: Path, kind: str, cfg: dict | None = None, *, priority: int = 0,
            label: str = "", wait_max: float | None = None, mem_floor_gb: float | None = None,
            extra: dict | None = None, handoff=None):
    """Hold one `kind` slot for the duration of the with-block. Yields the slot index.
    `extra`: more fields for the queue note (queued() shows them to the holder). `handoff()`: asked at every poll
    while waiting; WAIT = keep waiting without taking a slot (and past wait_max), any other non-None value =
    stop waiting and raise HandedOff(value)."""
    cfg = cfg if cfg is not None else load_config(root)
    n = slot_count(cfg, kind)
    excl = exclusions(cfg, kind)
    floored = cfg_get(cfg, "limits.mem_floor_kinds", ["heavy"]) or []
    yields = yield_kinds(cfg, kind)
    yield_max = float(cfg_get(cfg, "limits.gate_yield_max_min", 60) or 0) * 60
    kdir = _kind_dir(root, kind)
    me = os.getpid()
    qfile = kdir / "queue" / f"{time.time_ns()}-{me}.q"
    entry = {**(extra or {}), "pid": me, "priority": priority, "ts": time.time(), "label": label, "why": ""}
    if kind != "gate" and os.environ.get("AK_GATE") == "1":
        entry["gate"] = True    # asked for by a running gate's command: goes ahead of other waiters
    qfile.write_text(json.dumps(entry))
    start = time.monotonic()
    fd = idx = None
    info = kdir / "slot-x.json"

    def note(why: str) -> None:
        if entry["why"] != why:
            entry["why"] = why
            _rewrite(qfile, entry)

    try:
        while fd is None:
            q = _queue_entries(kdir / "queue")
            # First come first served within priority, but up to n waiters may try at once.
            ahead = [e for e in q if e[3] != qfile]
            rank = next((i for i, e in enumerate(q) if e[3] == qfile), len(q))
            handed = handoff() if handoff else None
            if handed is WAIT:
                note("being tested in another merge's batch")
            elif handed is not None:
                raise HandedOff(handed)
            elif rank < n:
                with _picking(root):
                    busy_by = next((k for k in sorted(excl) if holders(root, k)), None)
                    floor = mem_floor_gb
                    if floor is None:
                        busy = sum(len(holders(root, k)) for k in floored if k in KINDS)
                        floor = mem_floor(cfg, kind, busy)
                        if kind == "gate" and n > 1 and holders(root, "gate"):     # a second gate
                            floor = max(floor, second_gate_floor(cfg))
                    avail = mem_available_gb() if floor else None
                    others = waiting_count(root, yields) if yields and time.monotonic() - start < yield_max else 0
                    # a holder may have claimed this waiter since the look above (claims are made under _picking)
                    late = handoff() if handoff else None
                    if late is not None:
                        handed = WAIT
                    elif busy_by:
                        note(f"a {busy_by} job is running")
                    elif others:
                        note(f"letting {others} queued {'/'.join(yields)} job(s) go first")
                    elif floor and avail is not None and avail < floor:
                        note(f"needs {floor:g} GB free, {avail:.1f} GB now")
                    else:
                        for i in range(n):
                            f = os.open(kdir / f"slot-{i}", os.O_RDWR | os.O_CREAT, 0o644)
                            try:
                                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            except BlockingIOError:
                                os.close(f)
                                continue
                            fd, idx = f, i
                            break
                        if fd is None:
                            note("all slots busy")
                        else:
                            info = kdir / f"slot-{idx}.json"
                            info.write_text(json.dumps({"pid": me, "label": label, "since": iso(),
                                                        "since_epoch": time.time()}))
                            qfile.unlink(missing_ok=True)   # out of the queue before a claimer looks again
            else:
                note(f"{rank} ahead")
            if fd is None:
                if wait_max is not None and time.monotonic() - start > wait_max and handed is not WAIT:
                    why = f", {entry['why']}" if entry["why"] else ""
                    raise NoSlot(f"no {kind} slot within {wait_max:.0f}s ({len(ahead)} ahead{why})")
                _wait_a_bit(start)
        qfile.unlink(missing_ok=True)
        try:
            yield idx
        finally:
            info.unlink(missing_ok=True)
    finally:
        qfile.unlink(missing_ok=True)
        if fd is not None:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)


def _note_pgid(root: Path, kind: str, idx: int, pgid: int, max_hold: float | None = None) -> None:
    """Add the command's process group to the slot note (nice_others renices it while a gate runs), and how long the
    job may take, in seconds, for `ak slot status`."""
    info = _kind_dir(root, kind) / f"slot-{idx}.json"
    try:
        d = json.loads(info.read_text())
        d["pgid"] = pgid
        if max_hold:
            d["max_hold"] = max_hold
        info.write_text(json.dumps(d))
    except (OSError, ValueError):
        pass


def _kill_group(proc: subprocess.Popen, grace: float = 5.0) -> None:
    """Stop the child's process group (its own session, so pgid == its pid), TERM then KILL."""
    pgid = proc.pid
    if pgid == os.getpgid(0):  # never our own group
        return
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, signal.SIGTERM)
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=grace)
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, signal.SIGKILL)
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=1.0)


def _wait_held(root: Path, proc: subprocess.Popen, kind: str, idx: int, label: str, t0: float,
               max_hold: float | None, grace: float) -> int | None:
    """Wait for the command. Past max_hold: warn once, then stop it `grace` seconds later unless spared.
    Returns its exit code, or None when it was stopped."""
    if not max_hold:
        return proc.wait()
    warned = None
    spare_logged = False
    me = os.getpid()
    while True:
        held = time.monotonic() - t0
        step = max(0.05, min(1.0, max_hold - held if held < max_hold else 1.0))
        try:
            return proc.wait(timeout=step)
        except subprocess.TimeoutExpired:
            pass
        held = time.monotonic() - t0
        if held < max_hold:
            continue
        if spared(root) & {me, proc.pid}:
            if not spare_logged:
                log_event(root, "slot_spared", slot_kind=kind, slot=idx, label=label, pid=me)
                spare_logged = True
            continue
        spare_logged = False
        if warned is None:
            warned = time.monotonic()
            log_event(root, "slot_overdue", slot_kind=kind, slot=idx, label=label, pid=me,
                      held_sec=round(held), grace_sec=round(grace))
            print(f"ak slot: {kind} slot held over {max_hold / 60:.0f} min; "
                  + (f"stopping in {grace / 60:.0f} min unless spared (ak slot spare {me})" if grace else "stopping"),
                  file=sys.stderr)
        if time.monotonic() - warned >= grace:
            _kill_group(proc)
            log_event(root, "slot_timeout", slot_kind=kind, slot=idx, label=label, held_sec=round(held))
            print(f"ak slot: {kind} slot held over {max_hold / 60:.0f} min; stopped", file=sys.stderr)
            return None


TESTS_SCOPE = "agentrykit-tests-"        # `ak load` counts these groups as tests and builds
OWN_WEIGHT = 50                          # its job had its turn: half a chat, five times all work outside the queue


def own_share(cmd: list[str] | str) -> list[str] | None:
    """The command in a cgroup of its own with half a normal share of CPU and disk, so whatever the owner
    uses goes first and an idle machine still gives it everything. A nice value alone does nothing across tmux panes:
    each is a cgroup with an equal share. systemd-run becomes the command: same pid, session, variables and exit code.
    None: this machine has no systemd user session (macOS, a container)."""
    exe = shutil.which("systemd-run")
    if not exe or os.environ.get("AGENTRYKIT_NO_SCOPE"):
        return None
    base = [exe, "--user", "--scope", "--quiet", "--collect", "-p", f"CPUWeight={OWN_WEIGHT}", "-p", f"IOWeight={OWN_WEIGHT}"]
    try:
        # newer systemd puts its own values for $NAME and $$ into the command unless told not to; before 254 no such option
        for head in ([*base, "--expand-environment=no"], base):
            if not subprocess.run([*head, "true"], capture_output=True, timeout=5).returncode:
                break
        else:
            return None
    except (OSError, subprocess.SubprocessError):
        return None
    return [*head, f"--unit={TESTS_SCOPE}{os.getpid()}-{time.monotonic_ns()}", "--",
            *(["/bin/sh", "-c", cmd] if isinstance(cmd, str) else cmd)]


class _Ended(BaseException):
    """A signal ended the job while it waited in the queue; `args[0]` is the signal."""


@contextlib.contextmanager
def _ended_by_signal():
    """While a job waits, a signal that ends it raises _Ended: the queue note goes, and the job can say so."""
    def _end(signum, _frame):
        raise _Ended(signum)
    old = {}
    try:
        for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            with contextlib.suppress(ValueError):  # not main thread
                if signal.getsignal(s) is not signal.SIG_IGN:       # nohup: stays ignored
                    old[s] = signal.signal(s, _end)
        yield
    finally:
        for s, h in old.items():
            signal.signal(s, h)


@contextlib.contextmanager
def _own_or_beside(root: Path, kind: str, cfg: dict, **kw):
    """The project's slot for a run that has the machine's turn, or the number after them once others hold them all.
    Asked while it waits too: of two that start in one moment both saw the slot free, and the one that lost it stood
    still in the machine's second place until the first had ended."""
    beside = slot_count(cfg, kind) + SHORT_BESIDE
    slot = acquire(root, kind, cfg, handoff=lambda: beside if len(holders(root, kind)) >= slot_count(cfg, kind) else None, **kw)
    try:
        idx = slot.__enter__()
    except HandedOff:
        yield beside
        return
    with contextlib.ExitStack() as x:
        x.push(slot.__exit__)
        yield idx


def run_in_slot(root: Path, kind: str, cmd: list[str] | str, *, cfg: dict | None = None,
                priority: int = 0, label: str = "", wait_max: float | None = None,
                max_hold: float | None = None, cwd: str | None = None, full: bool | None = None, replace: bool = False,
                since: float = 0, back: bool = False) -> int:
    """`full`: a whole test suite, held to [home] full_test_hours; None = told by the command, already allowed.
    A ticket waits once for the machine's slot: a second run of it is refused, `replace` ends the older one and
    takes its place. `since`: it is in the queue since then; `back`: the short lane sent it back."""
    cfg = cfg if cfg is not None else load_config(root)
    asked = max_hold or 0
    if max_hold is None:
        max_hold = max_hold_sec(cfg, kind)
    shell = isinstance(cmd, str)
    text = cmd if shell else " ".join(cmd)
    label = label or text[:80]
    from agentrykit.board import norm_id, ticket_key
    ticket = os.environ.get("AGENTRYKIT_TICKET", "")
    if not ticket and (named := re.match(rf"(?:T|{re.escape(ticket_key(cfg))})-\d+\b", label)):    # a label that starts with one
        ticket = named.group()
    ticket = norm_id(ticket) if ticket else ""
    # a job that says it needs long is not short before it proved so; a type check says it out of habit
    narrow = is_type_check(cmd) or nightly.is_named_tests(cmd) and asked <= SHORT_MAX_SEC
    what = f"{cfg_get(cfg, 'project.name', '') or root.name}: {run_name(cmd)}"
    lane = {"what": what, "done": {}} if kind not in IN_LINE or nightly.is_full(cfg, cmd) else short_lane(root, cfg, what, kind, narrow)
    trial = lane.pop("trial", 0)            # seconds it may take in the short lane while nothing shows that it is short
    stopped = False
    tree = _tree(cwd)
    if "done" in lane and not shell:
        lane["done"].update(key=dayrules.key(cmd))
    patient = False
    if kind != "gate" and not os.environ.get("AK_GATE") and not dayrules.night_item() and (most := dayrules.wait_max_sec()):
        patient = wait_max is None or wait_max >= most      # the day's limit, not one the caller set
        wait_max = most if patient else wait_max
    since = since or time.time()
    if ticket and kind in IN_LINE and one_heavy() and not in_turn() and (
            old := waiting_for(cfg_get(cfg, "project.name", "") or root.name, ticket)):
        waits = f"{ticket} already waits for the slot since {time.strftime('%H:%M', time.localtime(float(old['ts'])))} ({old.get('label', '')[:80]})"
        if not replace:
            print(f"ak slot: not run: {waits}. It runs the files as they are when its turn comes. Another command? Put both "
                  "into one and add --replace: it takes that place in the queue", file=sys.stderr)
            return 3
        with contextlib.suppress(OSError):
            os.kill(int(old["pid"]), signal.SIGTERM)
        since = float(old["ts"])
        print(f"ak slot: {waits}; ended, this one takes its place", file=sys.stderr)
    turn = (heavy_turn(root, cfg, label, since=since, tree=tree, kind=kind, tickets=[ticket] if ticket else [], wait_max=wait_max,
                       lane=lane, patient=patient, over=_over(since) if back and patient else None)
            if kind in IN_LINE else contextlib.nullcontext())
    asked = time.monotonic()
    proc = None
    try:
        # the machine's slot first: a gate that holds it may need this project's slot for its own heavy job
        # the short lane runs beside a heavy job that may hold the project's slot, so it takes the number after them
        # so does the project's second run at a time, when its first one holds the project's only slot
        with _ended_by_signal(), turn as mine, contextlib.nullcontext(slot_count(cfg, kind) + mine - SHORT) if is_short(mine) \
                else (_own_or_beside if mine is not None and kind == "heavy" else acquire)(
                root, kind, cfg, priority=priority, label=label, mem_floor_gb=None if mine is None else 0,
                wait_max=None if wait_max is None else max(60 if patient else 0, wait_max - (time.monotonic() - asked))) as idx:
            if full and (why := nightly.refusal(root, cfg, suite=_what(cmd))):     # another one ran while this waited
                print(f"ak slot: not run: {why}", file=sys.stderr)
                return 3
            if dayrules.day_began():
                print("ak slot: not run: the day began while it waited; it stays on the night list", file=sys.stderr)
                return 3
            here = dayrules.tree_state(tree)
            t0 = time.monotonic()
            trial = trial if is_short(mine) and (not max_hold or trial < max_hold) else 0
            apart = own_share(cmd) if kind == "heavy" else None
            proc = subprocess.Popen(apart or cmd, shell=shell and not apart, cwd=cwd, start_new_session=True,
                                    env={**os.environ, **slot_env(cfg, kind, idx),
                                         **({} if mine is None else turn_env()),
                                         **(short_env() if is_short(mine) else {})})
            _note_pgid(root, kind, idx, proc.pid, max_hold)
            if not os.environ.get("AK_GATE"):               # inside a gate: the gate's own nice value (limits.gate_nice)
                with contextlib.suppress(OSError):
                    os.setpriority(os.PRIO_PGRP, proc.pid, 19)
            old = {}

            def _forward(signum, _frame):
                _kill_group(proc)
                raise KeyboardInterrupt

            for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                with contextlib.suppress(ValueError):  # not main thread
                    old[s] = signal.signal(s, _forward)
            try:
                if trial:
                    try:
                        rc = proc.wait(timeout=trial)
                    except subprocess.TimeoutExpired:
                        rc, stopped = None, True
                        lane["done"]["stopped"] = True
                        _kill_group(proc)
                else:
                    rc = _wait_held(root, proc, kind, idx, label, t0, max_hold,
                                    float(cfg_get(cfg, "limits.hold_grace_min", 0) or 0) * 60)
                lane.get("done", {})["rc"] = 124 if rc is None else rc
                if rc is None and not stopped:
                    return 124
            except KeyboardInterrupt:
                return 130
            finally:
                for s, h in old.items():
                    signal.signal(s, h)
                # leader done or not, sweep anything left in its group (our own PIDs only)
                _kill_group(proc, grace=0 if proc.poll() is not None else 5.0)
                if "done" in lane:      # files that changed while it ran: its result is no commit's
                    lane["done"].update(here if dayrules.tree_state(tree) == here else {**here, "unsaved": -1})
                    if not shell:
                        lane["done"]["exact"] = dayrules.exact(cmd, cwd or os.getcwd(), tree)
                if dayrules.limit_sec() and dayrules.is_day() and time.monotonic() - t0 > dayrules.limit_sec():
                    log_event(root, "day_run_long", label=label[:200], secs=round(time.monotonic() - t0))
            if full and rc is not None and 0 <= rc < 124:
                nightly.record(root, cfg, suite=_what(cmd))
            if rc == 0 and not shell and kind != "gate" and os.path.realpath(cwd or os.getcwd()) == os.path.realpath(tree) \
                    and dayrules.tree_state(tree) == here:
                from agentrykit import maincheck
                maincheck.outside(root, cfg, cmd, tree, here, round(time.monotonic() - t0))
            if not stopped:
                return rc
    except NoSlot as e:
        print(f"ak slot: not run: {e}. It gave its place up; go on with other work and start it again later", file=sys.stderr)
        if back and patient:
            from agentrykit import sweep
            with contextlib.suppress(Exception):        # the exit code says it too
                sweep.tell_top(root, cfg, f"The test run \"{label}\" gave up its place in the queue without a full turn: {e}. "
                                          "The short lane had stopped it as too long. Start it again if it is still needed.")
        return 125
    except _Ended as e:
        if proc is None:        # an empty log would look like a pass
            print(f"ak slot: ended while waiting in the queue, the command never started: {label}", file=sys.stderr)
        else:                   # between its start and its own handlers
            _kill_group(proc)
        return 128 + e.args[0]
    print(f"ak slot: stopped after {trial / 60:g} min, too long for the short lane; it starts again from the beginning in the "
          "normal line", file=sys.stderr)
    return run_in_slot(root, kind, cmd, cfg=cfg, priority=priority, label=label, wait_max=wait_max, max_hold=max_hold, cwd=cwd,
                       full=full, replace=replace, since=since, back=True)


BACK_SEC = 4 * 3600     # a run the short lane sent back waits at most this long for its full turn


def _over(since: float):
    """A run the short lane sent back is not held to the waiting limit. Instead: a function that says why it gives
    up after all ("" = it waits on)."""
    pid = os.environ.get("CLAUDE_PID", "")      # the chat's own process; a run started in a terminal has none
    seen = 0.0

    def why() -> str:
        nonlocal seen
        if pid.isdigit():
            try:
                now = procfs.age(pid)
            except (OSError, ValueError, IndexError):
                now = -1.0
            if now < seen:                      # it ended, or its number went to a younger process
                return "the chat that started it is gone"
            seen = now
        return f"it waited {BACK_SEC / 3600:g} hours" if awake(since) > BACK_SEC else ""
    return why


# ---------------------------------------------------------------- machine-wide gate slots

def machine_gate_max() -> int:
    """`[home] max_gates` in the machine registry (default 2): gates of all projects that may run at once."""
    try:
        from agentrykit import registry
        return max(1, int(registry.home_value("max_gates")))
    except Exception:  # noqa: BLE001 - no readable registry: the default
        return 2


def machine_load() -> float:
    """The 1-minute load average; AGENTRYKIT_GATE_LOAD overrides it (the test suite pins it)."""
    v = os.environ.get("AGENTRYKIT_GATE_LOAD")
    if v:
        return float(v)
    try:
        return os.getloadavg()[0]
    except OSError:
        return 0.0


def one_heavy() -> bool:
    """`[home] one_heavy_run`: gates, heavy jobs and local main checks of all projects share one slot."""
    try:
        from agentrykit import registry
        return bool(int(registry.home_value("one_heavy_run")))
    except Exception:  # noqa: BLE001 - no readable registry: the default, off
        return False


def two_heavy() -> bool:
    """`[home] one_heavy_run = 2`: a second heavy run beside the first, from another project."""
    from agentrykit import registry
    try:
        return int(registry.home_value("one_heavy_run")) == 2
    except Exception:  # noqa: BLE001 - no readable registry: the default, off
        return False


def machine_gate_limit() -> tuple[int, str]:
    """(gates that may run at once, why it is lower than [home] max_gates or ""): under load (the 1-minute load
    average over the core count) at most 1, so gates of several projects do not slow each other down."""
    if one_heavy():
        if in_use():
            return 1, "one run at a time while the computer is in use: [home] one_run_in_use_min"
        if two_heavy():
            free = mem_available_gb()
            if free is None or free >= SHORT_FREE_GB:
                return 2, ""
            return 1, f"one heavy run at a time: {free:.1f} GB free, a second one needs {SHORT_FREE_GB:g}"
        return 1, "one heavy run at a time: [home] one_heavy_run"
    n = machine_gate_max()
    load, cores = machine_load(), os.cpu_count() or 1
    if n > 1 and load > cores:
        return 1, f"load {load:.1f} > {cores} cores: 1 gate at a time"
    return n, ""


_touched: tuple[float, float | None] = (float("-inf"), None)      # when we asked, and the seconds since the last touch then


def idle_sec() -> float | None:
    """Seconds since the keyboard or mouse was last touched, from GNOME; None: not known. Asked at most every 5 s."""
    global _touched
    now = time.monotonic()
    if now - _touched[0] >= 5:
        got = None
        bus = os.environ.get("DBUS_SESSION_BUS_ADDRESS") or f"unix:path=/run/user/{os.getuid()}/bus"
        with contextlib.suppress(OSError, subprocess.SubprocessError, ValueError, IndexError):
            r = subprocess.run(["gdbus", "call", "--session", "--timeout", "3", "--dest", "org.gnome.Mutter.IdleMonitor",
                                "--object-path", "/org/gnome/Mutter/IdleMonitor/Core",
                                "--method", "org.gnome.Mutter.IdleMonitor.GetIdletime"],
                               capture_output=True, text=True, timeout=5, env={**os.environ, "DBUS_SESSION_BUS_ADDRESS": bus})
            got = int(re.findall(r"\d+", r.stdout.replace("uint64", ""))[0]) / 1000
        _touched = now, got
    return _touched[1]


def in_use() -> bool:
    """`[home] one_run_in_use_min`: somebody used this computer in the last so many minutes. Not known = in use."""
    from agentrykit import registry
    try:
        limit = int(registry.home_value("one_run_in_use_min")) * 60
    except Exception:  # noqa: BLE001 - no readable registry: the default, off
        return False
    return bool(limit) and ((idle := idle_sec()) is None or idle < limit)


def priority_rank(priority: str | None) -> int:
    """A board priority as a queue priority (higher goes first): P0 2, P1 1, P2 0; unknown = P1."""
    return {"P0": 2, "P1": 1, "P2": 0}.get(str(priority or "P1"), 1)


def machine_dir() -> Path:
    from agentrykit import util
    d = util.xdg_state_home() / util.APP / "_home" / "gate-slots"
    (d / "queue").mkdir(parents=True, exist_ok=True)
    return d


SHORT = 99              # the short lane's slot number, beside the heavy run's 0
SHORT_MAX_SEC = 8 * 60  # a run in it longer than this no longer keeps the next one out
SHORT_BESIDE = 4         # at most so many at once, overstaying ones included
SHORT_FREE_GB = 8.0     # the short lane is closed while less memory is free
SHORT_WORKERS = 2


def short_lane(root: Path, cfg: dict, what: str, kind: str = "", narrow: bool = False) -> dict:
    """machine_gate's `what` and `short` for a job. Short = its last successful run took at most
    `[home] short_lane_min` and none since then took longer; without a successful run it waits in the normal line.
    `narrow` (it names its test files, or is a type check): it may go in while no run of it was too long, red ones
    before it or not, with `trial` seconds to finish; stopped there it is one that was too long."""
    from agentrykit import registry, worktime
    try:
        limit = int(registry.home_value("short_lane_min")) * 60
    except Exception:  # noqa: BLE001 - no readable registry: the default, off
        limit = 0
    if not limit or not one_heavy():
        return {"what": what, "done": {}}
    # a red run that ended after seconds says nothing about the length; one that was too long does
    mine = [r for r in worktime.rows(time.time() - 14 * 86400) if r.get("what") == what and r.get("secs")]
    too_long = lambda r: r["secs"] > limit or bool(r.get("stopped"))  # noqa: E731
    last = next((r for r in reversed(mine) if r.get("rc") == 0 or too_long(r)), None)
    long_now = any(is_short(h["slot"]) and h.get("what") == what and _overstays(machine_dir(), h["slot"])
                   for h in _holders(machine_dir()))
    if not (not too_long(last) if last else narrow) or long_now:
        return {"what": what, "done": {}}

    def closed() -> str:
        if in_use():
            return "one run at a time while the computer is in use"
        busy_by = next((k for k in sorted(exclusions(cfg, kind)) if holders(root, k)), None) if kind else None
        if busy_by:
            return f"a {busy_by} job is running"
        free, floor = mem_available_gb(), max(SHORT_FREE_GB, float(cfg_get(cfg, "limits.mem_floor_gb", 0) or 0))
        return f"{free:.1f} GB free, the short lane needs {floor:g}" if free is not None and free < floor else ""
    return {"what": what, "short": closed, "done": {}, **({} if last else {"trial": limit})}


def short_env() -> dict:
    """A run in the short lane uses two test workers."""
    n = str(SHORT_WORKERS)
    return {"AK_GATE_WORKERS": n, "VITEST_MAX_WORKERS": n, "PYTEST_XDIST_AUTO_NUM_WORKERS": n,
            "GRADLE_OPTS": f"{os.environ.get('GRADLE_OPTS', '')} -Dorg.gradle.workers.max={n}".strip()}


def _what(cmd: list[str] | str, files: bool = False) -> str:
    """A command without what changes from run to run (files, numbers), to find how long it took last time. `files`:
    with the names of its files, so one slow test file says nothing about the others."""
    words = cmd.split() if isinstance(cmd, str) else [w for a in cmd for w in a.split()]
    if files:
        return " ".join(os.path.basename(w.rstrip("/")) for w in words if not re.fullmatch(r"-?[\d.]+", w))[:2000]
    return " ".join(os.path.basename(w) if i == 0 else w for i, w in enumerate(words)
                    if i == 0 or not re.search(r"[/\d]|\.\w+$", w))[:120]


_TYPE_CHECK = re.compile(r"(^|[\s/'\"])(tsc|vue-tsc|mypy|pyright|type-?check)(?=$|[\s'\":;])")


def is_type_check(cmd: list[str] | str) -> bool:
    return bool(_TYPE_CHECK.search(cmd if isinstance(cmd, str) else " ".join(cmd)))


def run_name(cmd: list[str] | str) -> str:
    """The name a run is remembered by. A shell's text and scripts keep theirs, or every one is just "bash" and one long
    run speaks for all of them."""
    from agentrykit import nightly
    if nightly.is_named_tests(cmd) or not isinstance(cmd, str) and "-c" in cmd and not is_type_check(cmd):
        return _what(cmd, files=True)
    words = cmd.split() if isinstance(cmd, str) else cmd[1:]
    return " ".join([_what(cmd), *(os.path.basename(w) for w in words if re.search(r"[/\d].*\.(sh|py|m?js|ts)$|^\w[\w-]*\.(sh|py|m?js|ts)$", w))])


AGED_SEC = 2 * 3600     # a main check that waited this long goes before everything but P0, so it never starves
DEADLINE_KEEP_SEC = 12 * 3600     # a deadline this long past no longer counts, so a forgotten one does not lead forever


def deadlines() -> dict:
    """{"<project>" or "<project>:<ticket>": epoch} set with `ak slot deadline`, without those long past."""
    try:
        d = json.loads((machine_dir() / "deadlines.json").read_text())
        return {str(k): float(v) for k, v in d.items() if float(v) > time.time() - DEADLINE_KEEP_SEC}
    except (OSError, ValueError, TypeError, AttributeError):
        return {}


def set_deadline(key: str, at: float | None) -> None:
    f = machine_dir() / "deadlines.json"
    with file_lock(f.with_suffix(".lock")):
        d = deadlines()
        d.pop(key, None)
        if at is not None:
            d[key] = at
        _rewrite(f, d)


def _machine_waiters(d: Path) -> list[dict]:
    """The machine queue in turn order: a run with --full-ok (something live), P0, then a main check that waited AGED_SEC, then the nearest deadline of the
    waiter's tickets or project, then priority, then arrival. Each note with its `file` and its `deadline` (epoch or None)."""
    out, dl = [], deadlines()
    for _k, ts, pid, f in _queue_entries(d / "queue"):
        try:
            w = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        name, prio = w.get("project", ""), int(w.get("priority", 1))
        w["deadline"] = min((dl[k] for k in (name, *(f"{name}:{t}" for t in w.get("tickets") or ())) if k in dl),
                            default=None)
        w["file"] = f
        w["aged"] = bool(w.get("ages")) and awake(ts) >= AGED_SEC
        out.append(((-1 if w.get("live") else 0 if prio >= 2 else 1 if w["aged"] else 2, w["deadline"] or float("inf"), -prio, ts, pid), w))
    return _owed_first(d, [w for _k, w in sorted(out, key=lambda x: x[0])])


TURN_SEC = 30 * 60      # a project that waited this long without a turn gets the next one


def _no_turn(d: Path, project: str, sec: float) -> bool:
    """No run of this project had the machine in the last `sec` seconds."""
    return project not in {h.get("project") for h in _holders(d)} and awake(_turns(d, "turns.json").get(project, 0)) >= sec


def _owed_first(d: Path, waiters: list[dict]) -> list[dict]:
    """While one run goes at a time, P0 or a deadline of one project must not keep the others out for ever: the
    first run of a project whose oldest one waited TURN_SEC, with no turn in that time, goes before everybody. The one
    whose turn is longest ago first; after that one run the usual order holds again.
    Each waiter reckons the order itself, with the code it was started with: one without "fair" would not know that it is
    first, and it and the others would wait for each other."""
    if not one_heavy() or len({w.get("project") for w in waiters}) < 2 or machine_gate_limit()[0] > 1:
        return waiters
    turns, first, oldest = _turns(d, "turns.json"), {}, {}
    for w in waiters:
        if w.get("fair") and not w.get("hold"):
            name = w.get("project", "")
            first.setdefault(name, w)
            oldest[name] = min(oldest.get(name, float("inf")), float(w.get("ts", 0)))
    owed = [p for p in first if awake(oldest[p]) >= TURN_SEC and _no_turn(d, p, TURN_SEC)]
    if not owed:
        return waiters
    w = first[min(owed, key=lambda p: (turns.get(p, 0), oldest[p]))]
    w["owed"] = True
    return [w, *(x for x in waiters if x is not w)]


def turn_env() -> dict:
    """For the command a machine slot holder starts: what it starts in turn runs inside this slot (in_turn)."""
    return {"AK_MACHINE_GATE": str(os.getpid())}


def in_turn() -> bool:
    """This process was started by the command of a live machine slot holder. The holder is looked up, so a variable
    left in a background process after the slot was freed counts for nothing."""
    pid = os.environ.get("AK_MACHINE_GATE", "")
    return pid.isdigit() and any(int(h.get("pid", 0)) == int(pid) for h in _holders(machine_dir()))


def _short_order(waiters: list[dict], turns: dict) -> list[dict]:
    """The short lane's order: the project whose last turn there is longest ago, then _machine_waiters' order:
    nobody goes twice while another project waits, whatever the priority. One that can't start now is passed over."""
    return sorted((w for w in waiters if w.get("short") and not w.get("short_why")),
                  key=lambda w: turns.get(w.get("project", ""), 0))


def is_short(idx: int | None) -> bool:
    return isinstance(idx, int) and idx >= SHORT


def _tree(cwd: str | None = None) -> str:
    """The checkout a command runs in."""
    here = Path(cwd or os.getcwd()).resolve()
    return str(next((p for p in (here, *here.parents) if (p / ".git").exists()), here))


BESIDE = "a heavy run of this project is going and another project waits"


def _yields(d: Path, waiters: list[dict], me: Path, mine: dict) -> str:
    """`ak slot first`: why this run lets another project's go first ("" = it need not). Only while one of those could
    start, or waits for nothing but the others; never a run with --full-ok."""
    try:
        f = json.loads((d / "first.json").read_text())
        if mine.get("live") or mine["project"] not in f["before"] or time.time() >= f["until"]:
            return ""
    except (OSError, ValueError, KeyError, TypeError):
        return ""
    if any(w.get("project") == f["project"] and w["file"] != me and (not w.get("hold") or w.get("why") == BESIDE) for w in waiters):
        return f"{f['project']}'s runs go first until {time.strftime('%d %b %H:%M', time.localtime(f['until']))}"
    return ""


def _second(d: Path, waiters: list[dict], me: Path, mine: dict, n: int, why: str) -> str:
    """Why this run may not start beside or before the others now ("" = nothing against it). The second place is
    another project's; while none waits, also this project's, from another ticket and checkout. A run with a
    deadline needs to let only those others go first that are before it in the queue or whose project had no turn for
    TURN_SEC."""
    going = [h for h in _holders(d) if not is_short(h["slot"])]
    if going and n < 2:
        return why
    waiters = [w for w in waiters if not w.get("hold") or w["file"] == me]
    project = mine["project"]
    same = [h for h in going if h.get("project") == project]
    if same:
        if any(set(h.get("tickets") or ()) & set(mine["tickets"]) or (mine["tree"] and h.get("tree") == mine["tree"]) for h in same):
            return "a heavy run of the same ticket or checkout is going"
        at = next((i for i, w in enumerate(waiters) if w["file"] == me and w.get("deadline")), None)
        if any(w.get("project") != project and (at is None or i < at or awake(float(w.get("ts", 0))) >= TURN_SEC
                                                and _no_turn(d, w.get("project", ""), TURN_SEC))
               for i, w in enumerate(waiters)):
            return BESIDE
    for w in waiters:
        if w["file"] == me:
            break
        if w.get("project") == project:
            return "an earlier one of this project goes first"
    return ""


def waiting_for(project: str, ticket: str) -> dict | None:
    """The job of this ticket that already waits for the machine's slot (a merge's gate is none)."""
    return next((w for w in _machine_waiters(machine_dir()) if w.get("project") == project and ticket in (w.get("tickets") or ())
                 and w.get("pid") != os.getpid() and not str(w.get("label", "")).startswith(f"{project}: gate-")), None)


def _overstays(d: Path, i: int) -> bool:
    """The run in short lane `i` passed SHORT_MAX_SEC: it goes on, but the next one may start beside it."""
    try:
        h = json.loads((d / f"slot-{i}.json").read_text())
        return time.time() - float(h["since_epoch"]) > SHORT_MAX_SEC and _pid_alive(int(h["pid"]))
    except (OSError, ValueError, KeyError, TypeError):
        return False                    # taken a moment ago, its note is not written yet


def _take_short(d: Path) -> tuple[int, int] | None:
    """The short lane's lock and number, when only runs that overstay are in it."""
    got = None
    for i in range(SHORT, SHORT + SHORT_BESIDE):
        f = os.open(d / f"slot-{i}", os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(f)
            if _overstays(d, i):
                continue
            if got:
                os.close(got[0])
            return None
        if got:
            os.close(f)
        else:
            got = f, i
    return got


def _turns(d: Path, name: str = "short-turns.json") -> dict:
    """Project -> when it last took the short lane, or with turns.json any place (epoch)."""
    try:
        got = json.loads((d / name).read_text())
        return {k: float(v) for k, v in got.items()}
    except (OSError, ValueError, AttributeError, TypeError):
        return {}


@contextlib.contextmanager
def machine_gate(label: str = "", *, on_wait=None, priority: int = 1, project: str = "", tickets=(),
                 ready=None, wait_max: float | None = None, ages: bool = False, what: str = "", short=None, done: dict | None = None,
                 since: float = 0, tree: str = "", patient: bool = False, over=None):
    """Hold one of the machine's gate slots (any project) for the with-block, in _machine_waiters' order (a waiter
    takes a free slot only when no earlier waiter is left for it); flock()ed files as for a project's slots, so
    a dead holder frees its slot. `on_wait(n)` is called once when it has to wait. `[home] max_gates` and the load
    (machine_gate_limit) are reread each poll, so raising it lets a waiting merge in. `project`, `tickets`:
    shown in the queue (`ak slot status`, overview.json). `ready()`: why the job could not start now ("" = it
    could); until it can, others go past it. `ages`: moves up after AGED_SEC (main checks). `short()`: the job may
    also take the short lane, slot SHORT, unless this says why not (short_lane). Each turn is noted with its wait and
    its run time (worktime.note). `wait_max` seconds without a slot raise NoSlot; `patient`:
    not while the project had no turn in that time; `over()` takes the place of both: why it gives up
    ("" = not yet). Yields the slot index."""
    d = machine_dir()
    me = os.getpid()
    qfile = d / "queue" / f"{time.time_ns()}-{me}.q"
    entry = {"pid": me, "priority": int(priority), "ts": time.time(), "label": label, "project": project,
             "tickets": list(tickets), "why": "", "hold": False, "ages": ages, "short": bool(short),
             "tree": tree, "fair": True, "live": bool(os.environ.get("AK_SLOT_LIVE"))}
    if since:                       # it takes the place of one that waited since then
        entry["ts"] = since
    _rewrite(qfile, entry)
    start = time.monotonic()
    fd = idx = None
    told = False
    began = None
    waits: dict[str, float] = {}        # why it waited -> seconds
    try:
        while fd is None:
            t = time.monotonic()
            n, why = machine_gate_limit()
            if one_heavy() and in_use() and _holders(d):        # short ones and a second one too; everybody keeps their place
                n = 0
            waiters = _machine_waiters(d)
            hold = (ready() if ready else "") or _yields(d, waiters, qfile, entry) or (_second(d, waiters, qfile, entry, n, why) if n and two_heavy() else "")
            if (hold or why, bool(hold)) != (entry["why"], entry["hold"]):
                entry.update(why=hold or why, hold=bool(hold))
                _rewrite(qfile, entry)
            ahead = 0
            for w in waiters:
                if w["file"] == qfile:
                    break
                ahead += not w.get("hold")
            if short and (closed := short()) != entry.get("short_why", ""):
                entry["short_why"] = closed
                _rewrite(qfile, entry)
                waiters = _machine_waiters(d)
            if short and _short_order(waiters, _turns(d))[:1] == [w for w in waiters if w["file"] == qfile] \
                    and (got := _take_short(d)):
                fd, idx = got
                _rewrite(d / "short-turns.json", {**_turns(d), project: time.time()})   # under the lane's lock
                break
            if ahead < n and not hold:
                # take a slot only if more are free than waiters ahead of us, so a gate that frees its slot and
                # queues again (a bisect's next half) never takes it before another project's earlier waiter.
                free = 0
                for i in range(n):
                    f = os.open(d / f"slot-{i}", os.O_RDWR | os.O_CREAT, 0o644)
                    try:
                        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        os.close(f)
                        continue
                    if free == ahead:
                        fd, idx = f, i
                        break
                    free += 1
                    fcntl.flock(f, fcntl.LOCK_UN)
                    os.close(f)
            if fd is None:
                if over and (gone := over()):
                    raise NoSlot(gone)
                if not over and wait_max is not None and time.monotonic() - start > wait_max and not (
                        patient and _no_turn(d, project, wait_max)):
                    raise NoSlot(f"no machine slot within {wait_max:.0f}s ({ahead} ahead"
                                 + (f", {entry['why']})" if entry["why"] else ")"))
                if not told and on_wait:
                    on_wait(n)
                told = True
                _wait_a_bit(start)
                why = re.sub(r"\d[\d.:]*", "N", entry["why"])[:80] or "in line"
                waits[why] = waits.get(why, 0) + time.monotonic() - t
        info = d / f"slot-{idx}.json"
        began = time.monotonic()
        info.write_text(json.dumps({"pid": me, "label": label, "since": iso(), "since_epoch": time.time(),
                                    "priority": int(priority), "project": project, "tickets": list(tickets), "what": what,
                                    "tree": tree}))
        with file_lock(d / "turns.lock"):
            _rewrite(d / "turns.json", {**_turns(d, "turns.json"), project: time.time()})
        qfile.unlink(missing_ok=True)           # after the note, so nobody sees this run neither waiting nor going
        try:
            yield idx
        finally:
            info.unlink(missing_ok=True)
    finally:
        qfile.unlink(missing_ok=True)
        if fd is not None:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
        from agentrykit import worktime
        end = time.monotonic()
        worktime.note(**{"rc": None, **(done or {})}, waits={k: round(v) for k, v in waits.items() if v >= 1}, project=project, label=label[:120], what=what, short=is_short(idx),
                      wait=round((began or end) - start), secs=round(end - began) if began else 0)


def _cannot_start(root: Path, cfg: dict, kind: str) -> str:
    """Why a `kind` job of this project could not start even with the machine's slot ("" = it could)."""
    busy_by = next((k for k in sorted(exclusions(cfg, kind)) if holders(root, k)), None)
    if busy_by:
        return f"a {busy_by} job is running"
    # a project's slot under the machine's turn frees with it, so its next job keeps its place in the queue
    # only for heavy: `limits.browser_slots` stays the most a project opens at once (ports, memory)
    turn = {int(h.get("pid", 0)) for h in _holders(machine_dir())} if kind == "heavy" else set()
    if sum(int(h.get("pid", 0)) not in turn for h in holders(root, kind)) >= slot_count(cfg, kind):
        return f"the project's {kind} slots are busy"
    floor = mem_floor(cfg, kind, 0)
    avail = mem_available_gb() if floor else None
    if floor and avail is not None and avail < floor:
        return f"needs {floor:g} GB free, {avail:.1f} GB now"
    return ""


def heavy_turn(root: Path, cfg: dict, label: str, *, kind: str = "", tickets=(), wait_max: float | None = None,
               ages: bool = False, lane: dict | None = None, since: float = 0, tree: str = "", patient: bool = False,
               over=None):
    """The machine's one heavy slot for a job that is no merge gate. Nothing to wait for while
    `[home] one_heavy_run` is off or the job runs inside a holder's command. A ticket's job goes by its priority,
    any other as P2."""
    if not one_heavy() or in_turn():
        return contextlib.nullcontext()
    from agentrykit.merge import gate_priority
    name = cfg_get(cfg, "project.name", "") or root.name
    return machine_gate(f"{name}: {label}", project=name, tickets=tickets, wait_max=wait_max, ages=ages, since=since, tree=tree,
                        patient=patient, over=over, priority=gate_priority(root, tickets) if tickets else 0,
                        ready=(lambda: _cannot_start(root, cfg, kind)) if kind else None, **(lane or {}))


def machine_status() -> dict:
    d = machine_dir()
    waiting = []
    for w in _machine_waiters(d):
        w.pop("file")
        w["waited_sec"] = round(awake(float(w.get("ts", time.time()))))
        waiting.append(w)
    n, why = machine_gate_limit()
    return {"slots": machine_gate_max(), "limit": n, "why": why, "holders": _holders(d), "waiting": waiting}


_PNAME = {2: "P0", 1: "P1", 0: "P2"}


def machine_lines(st: dict) -> list[str]:
    lim = f" (now {st['limit']}: {st['why']})" if st.get("why") else ""
    lines = [f"{'gates':8} {sum(not is_short(h['slot']) for h in st['holders'])}/{st['slots']} busy, {len(st['waiting'])} waiting{lim}  "
             "(all projects on this machine: [home] max_gates)"]
    for h in st["holders"]:
        slot = "short lane" if is_short(h["slot"]) else f"slot {h['slot']}"
        lines.append(f"  {slot}: pid {h['pid']} {h['held_sec'] // 60}m  {h.get('label', '')}")
    for w in st["waiting"]:
        p = _PNAME.get(int(w.get("priority", 1)), "P?")
        by = time.strftime(" by %d %b %H:%M", time.localtime(w["deadline"])) if w.get("deadline") else ""
        by += "  next: its project had no turn for 30 min" if w.get("owed") else ""
        hold = (" moved up" if w.get("aged") else "") + (f" [{w['why']}]" if w.get("hold") else "")
        lines.append(f"  queued {p}{by}: pid {w['pid']} {w['waited_sec']}s{hold}  {w.get('label', '')}")
    return lines


def machine_queue() -> dict:
    """The machine's gate queue for `_home/overview.json`: running gates, then waiters in turn order."""
    st = machine_status()
    keep = ("project", "tickets", "label", "pid")
    return {"max": st["slots"], "limit": st["limit"], "why": st["why"],
            "running": [{**{k: h.get(k) for k in keep}, "priority": _PNAME.get(int(h.get("priority", 1)), "P1"),
                         "held_sec": h["held_sec"]} for h in st["holders"]],
            "waiting": [{**{k: w.get(k) for k in keep}, "priority": _PNAME.get(int(w.get("priority", 1)), "P1"),
                         "waited_sec": w["waited_sec"]} for w in st["waiting"]]}


def status(root: Path, cfg: dict | None = None, nice_over: bool = True) -> dict:
    """Every kind's slots. `nice_over=False` skips the gate's renice check, a full /proc scan."""
    cfg = cfg if cfg is not None else load_config(root)
    out = {}
    spare = spared(root)
    for kind in KINDS:
        kdir = _kind_dir(root, kind)
        hs = holders(root, kind)
        for h in hs:
            h["spared"] = int(h.get("pid", 0)) in spare
            try:   # a gate's current run (its candidate), which a restack or bisect step starts over
                c = json.loads((kdir / "candidate" / f"{h['slot']}.json").read_text())
            except (OSError, ValueError):
                c = None
            if c and int(c.get("pid", 0) or 0) == int(h.get("pid", 0)):
                h["run_sec"], h["restacks"] = round(awake(float(c.get("ts", time.time())))), int(c.get("restacks") or 0)
        waiting = []
        for _p, ts, pid, f in _queue_entries(kdir / "queue"):
            try:
                d = json.loads(f.read_text())
            except (OSError, ValueError):
                continue
            d["waited_sec"] = round(awake(ts))
            waiting.append(d)
        out[kind] = {"slots": slot_count(cfg, kind), "holders": hs, "waiting": waiting,
                     "max_hold_min": round((max_hold_sec(cfg, kind) or 0) / 60), "excludes": sorted(exclusions(cfg, kind))}
        if nice_over and kind == "gate" and hs:
            out[kind]["nice_over"] = gate_nice_over(root, cfg)
    return out


def status_lines(st: dict) -> list[str]:
    """`ak slot status` as text, also the cockpit's slots view."""
    lines = []
    for kind, s in st.items():
        ex = f"  (not beside {', '.join(s['excludes'])})" if s.get("excludes") else ""
        lines.append(f"{kind:8} {len(s['holders'])}/{s['slots']} busy, {len(s['waiting'])} waiting{ex}")
        for h in s["holders"]:
            mins = h["held_sec"] // 60
            most = h["max_hold"] / 60 if h.get("max_hold") else s.get("max_hold_min")      # what the job asked for goes first
            over = " OVER" if most and mins >= most else ""
            spare = " spared" if h.get("spared") else ""
            run = ""
            if "run_sec" in h:   # the slot's age counts every restack and bisect step; this run alone
                again = f", restacked {h['restacks']}x" if h.get("restacks") else ""
                run = f" (this run {h['run_sec'] // 60}m{again})"
            lines.append(f"  slot {h['slot']}: pid {h['pid']} {mins}m{run}{over}{spare}  {h.get('label', '')}")
        for o in s.get("nice_over", ()):
            lines.append(f"  WARN {nice_over_line(o)}")
        if s["waiting"]:
            lines.append("  queue order: a gate's job first, then priority (higher goes first, default 0), then arrival")
        for w in s["waiting"]:
            why = f" [{w['why']}]" if w.get("why") else ""
            gate = " gate" if w.get("gate") else ""
            lines.append(f"  queued p{w.get('priority', 0)}{gate}: pid {w['pid']} {w['waited_sec']}s{why}  {w.get('label', '')}")
    return lines


def _cmd_run(args) -> int:
    cmd = list(args.cmd)
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        print("ak slot run: give a command after --", file=sys.stderr)
        return 2
    root = repo_root()
    cfg = load_config(root)
    full = nightly.hours() is not None and nightly.is_full(cfg, cmd)
    ok = args.full_ok or os.environ.get("AK_FULL_OK") or ("a merge gate" if os.environ.get("AK_GATE") else "")
    if full and ok:
        full = False
        if ok not in ("a merge gate", "main check"):
            log_event(root, "full_run_ok", reason=ok, cmd=shlex.join(cmd)[:300])
    if full and (why := nightly.refusal(root, cfg, suite=_what(cmd))):
        print(f"ak slot: not run: {why}. Only for a rollback, or a repair of something badly broken live: "
              'ak slot run --full-ok "why" -- ...', file=sys.stderr)
        return 3
    if (rc := dayrules.before(root, cfg, args.kind, cmd, label=args.label or " ".join(cmd)[:80], ok=ok, again=args.again,
                              stated=args.max_hold * 60 if args.max_hold else None, argv=["ak", *sys.argv[1:]])) is not None:
        return rc
    if dayrules.night_item():
        args.wait_max = None
    if args.full_ok:
        os.environ["AK_SLOT_LIVE"] = "1"        # `ak slot first` of another project does not hold it
    return run_in_slot(root, args.kind, cmd, cfg=cfg, full=full, replace=args.replace, priority=args.priority, label=args.label or "",
                       wait_max=args.wait_max, max_hold=(args.max_hold * 60 if args.max_hold else None))


def _cmd_status(args) -> int:
    st = status(repo_root())
    mst = machine_status()
    if args.json:
        print(json.dumps({**st, "machine_gates": mst}, indent=2))
        return 0
    print("\n".join(status_lines(st) + machine_lines(mst)))
    return 0


def _cmd_deadline(args) -> int:
    if not args.what:
        for k, at in sorted(deadlines().items(), key=lambda x: x[1]):
            print(time.strftime("%Y-%m-%d %H:%M", time.localtime(at)), k)
        return 0
    root = repo_root()
    name = cfg_get(load_config(root), "project.name", "") or root.name
    from agentrykit.board import norm_id
    key = name if args.what == "project" else f"{name}:{norm_id(args.what)}"
    at = None
    if args.when != "off":
        try:
            at = time.mktime(time.strptime(args.when or "", "%Y-%m-%d %H:%M"))
        except ValueError:
            print('ak slot deadline: give the time as "YYYY-MM-DD HH:MM", or off', file=sys.stderr)
            return 2
    set_deadline(key, at)
    print(f"{key}: " + (f"deadline {args.when}" if at else "no deadline"))
    return 0


def _cmd_spare(args) -> int:
    root = repo_root()
    if args.pid is None:
        for pid in sorted(spared(root)):
            print(pid)
        return 0
    set_spare(root, args.pid, not args.off, args.note or "")
    print(f"pid {args.pid} {'is no longer spared' if args.off else 'spared: its slot is never stopped for holding long'}")
    return 0


def register(sub) -> None:
    p = sub.add_parser("slot", help="run heavy work in a bounded slot (gate, heavy, browser, emulator)")
    ss = p.add_subparsers(dest="slot_cmd", metavar="<run|status|deadline|first|spare|night|allow|day>")
    r = ss.add_parser("run", help="wait for a slot, run the command, free the slot")
    r.add_argument("--kind", choices=KINDS, default="heavy")
    r.add_argument("--priority", type=int, default=0, help="higher goes first (default 0)")
    r.add_argument("--label", default="", help="shown in `ak slot status`; one that starts with a ticket (T-12 ...) gets its priority and deadline")
    r.add_argument("--wait-max", type=float, default=None, help="give up after N seconds (exit 125)")
    r.add_argument("--max-hold", type=float, default=None, help="minutes before the command is stopped")
    r.add_argument("--full-ok", metavar="WHY", default="", help="run a whole test suite outside the night "
                   "([home] full_test_hours), or a long run by day: a rollback or an urgent repair; the reason is logged")
    r.add_argument("--again", action="store_true", help="run it although it was green on this very commit")
    r.add_argument("--replace", action="store_true", help="end this ticket's run that still waits and take its place in the queue")
    r.add_argument("cmd", nargs="+", help="-- command and args")
    r.set_defaults(func=_cmd_run)
    s = ss.add_parser("status", help="who holds and who waits")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=_cmd_status)
    dl = ss.add_parser("deadline", help="when a ticket's or this project's runs must be done: nearest goes first")
    dl.add_argument("what", nargs="?", default="", help="T-n, or `project` for all its runs (none: list them)")
    dl.add_argument("when", nargs="?", default="", help='"YYYY-MM-DD HH:MM", or off')
    dl.set_defaults(func=_cmd_deadline)
    sp = ss.add_parser("spare", help="never stop this holder for holding long (no pid: list the spared)")
    sp.add_argument("pid", type=int, nargs="?")
    sp.add_argument("--off", action="store_true", help="take it off the list")
    sp.add_argument("--note", default="", help="why (kept beside the pid)")
    sp.set_defaults(func=_cmd_spare)
    dayrules.register(ss)
    p.set_defaults(func=lambda a: (p.print_help(), 0)[1])
