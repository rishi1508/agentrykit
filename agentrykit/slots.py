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
- gate first: the gate command runs with AK_GATE=1, so a slot its script asks for (say `ak slot run -- npm test`,
  a heavy one) queues ahead of every waiter that is not a gate's, and gets that kind's next free slot.

Exit code: the command's, 124 on max-hold timeout, 125 if no slot within --wait-max.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from agentrykit import procfs

from agentrykit._ccommon import (cfg_get, iso, load_config, log_event, mem_available_gb,
                                 repo_root, state_dir)
from agentrykit.sleepclock import awake

KINDS = ("gate", "heavy", "browser", "emulator")
POLL = 0.25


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
                time.sleep(POLL)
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


def _note_pgid(root: Path, kind: str, idx: int, pgid: int) -> None:
    """Add the command's process group to the slot note (nice_others renices it while a gate runs)."""
    info = _kind_dir(root, kind) / f"slot-{idx}.json"
    try:
        d = json.loads(info.read_text())
        d["pgid"] = pgid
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


def run_in_slot(root: Path, kind: str, cmd: list[str] | str, *, cfg: dict | None = None,
                priority: int = 0, label: str = "", wait_max: float | None = None,
                max_hold: float | None = None, cwd: str | None = None) -> int:
    cfg = cfg if cfg is not None else load_config(root)
    if max_hold is None:
        max_hold = max_hold_sec(cfg, kind)
    shell = isinstance(cmd, str)
    text = cmd if shell else " ".join(cmd)
    label = label or text[:80]
    try:
        with acquire(root, kind, cfg, priority=priority, label=label, wait_max=wait_max) as idx:
            t0 = time.monotonic()
            proc = subprocess.Popen(cmd, shell=shell, cwd=cwd, start_new_session=True,
                                    env={**os.environ, **slot_env(cfg, kind, idx)})
            _note_pgid(root, kind, idx, proc.pid)
            old = {}

            def _forward(signum, _frame):
                _kill_group(proc)
                raise KeyboardInterrupt

            for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                with contextlib.suppress(ValueError):  # not main thread
                    old[s] = signal.signal(s, _forward)
            try:
                rc = _wait_held(root, proc, kind, idx, label, t0, max_hold,
                                float(cfg_get(cfg, "limits.hold_grace_min", 0) or 0) * 60)
                if rc is None:
                    return 124
            except KeyboardInterrupt:
                return 130
            finally:
                for s, h in old.items():
                    signal.signal(s, h)
                # leader done or not, sweep anything left in its group (our own PIDs only)
                _kill_group(proc, grace=0 if proc.poll() is not None else 5.0)
            return rc
    except NoSlot as e:
        print(f"ak slot: {e}", file=sys.stderr)
        return 125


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


def machine_gate_limit() -> tuple[int, str]:
    """(gates that may run at once, why it is lower than [home] max_gates or ""): under load (the 1-minute load
    average over the core count) at most 1, so gates of several projects do not slow each other down."""
    n = machine_gate_max()
    load, cores = machine_load(), os.cpu_count() or 1
    if n > 1 and load > cores:
        return 1, f"load {load:.1f} > {cores} cores: 1 gate at a time"
    return n, ""


def priority_rank(priority: str | None) -> int:
    """A board priority as a queue priority (higher goes first): P0 2, P1 1, P2 0; unknown = P1."""
    return {"P0": 2, "P1": 1, "P2": 0}.get(str(priority or "P1"), 1)


def machine_dir() -> Path:
    from agentrykit import util
    d = util.xdg_state_home() / util.APP / "_home" / "gate-slots"
    (d / "queue").mkdir(parents=True, exist_ok=True)
    return d


@contextlib.contextmanager
def machine_gate(label: str = "", *, on_wait=None, priority: int = 1, project: str = "", tickets=()):
    """Hold one of the machine's gate slots (any project) for the with-block: higher `priority` first (priority_rank:
    P0 = 2), then first come, first served (a waiter takes a free slot only when no earlier waiter is left for it); flock()ed files as for a project's slots, so a dead holder frees its slot. `on_wait(n)` is called once
    when it has to wait. `[home] max_gates` and the load (machine_gate_limit) are reread each poll, so raising it
    lets a waiting merge in. `project`, `tickets`: shown in the queue (`ak slot status`, overview.json).
    Yields the slot index."""
    d = machine_dir()
    me = os.getpid()
    qfile = d / "queue" / f"{time.time_ns()}-{me}.q"
    entry = {"pid": me, "priority": int(priority), "ts": time.time(), "label": label, "project": project,
             "tickets": list(tickets), "why": ""}
    qfile.write_text(json.dumps(entry))
    fd = idx = None
    told = False
    try:
        while fd is None:
            n, why = machine_gate_limit()
            if why != entry["why"]:
                entry["why"] = why
                _rewrite(qfile, entry)
            q = _queue_entries(d / "queue")
            ahead = next((i for i, e in enumerate(q) if e[3] == qfile), len(q))
            if ahead < n:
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
                if not told and on_wait:
                    on_wait(n)
                told = True
                time.sleep(POLL)
        qfile.unlink(missing_ok=True)
        info = d / f"slot-{idx}.json"
        info.write_text(json.dumps({"pid": me, "label": label, "since": iso(), "since_epoch": time.time(),
                                    "priority": int(priority), "project": project, "tickets": list(tickets)}))
        try:
            yield idx
        finally:
            info.unlink(missing_ok=True)
    finally:
        qfile.unlink(missing_ok=True)
        if fd is not None:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)


def machine_status() -> dict:
    d = machine_dir()
    waiting = []
    for _p, ts, _pid, f in _queue_entries(d / "queue"):
        try:
            w = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        w["waited_sec"] = round(awake(ts))
        waiting.append(w)
    n, why = machine_gate_limit()
    return {"slots": machine_gate_max(), "limit": n, "why": why, "holders": _holders(d), "waiting": waiting}


_PNAME = {2: "P0", 1: "P1", 0: "P2"}


def machine_lines(st: dict) -> list[str]:
    lim = f" (now {st['limit']}: {st['why']})" if st.get("why") else ""
    lines = [f"{'gates':8} {len(st['holders'])}/{st['slots']} busy, {len(st['waiting'])} waiting{lim}  "
             "(all projects on this machine: [home] max_gates)"]
    for h in st["holders"]:
        lines.append(f"  slot {h['slot']}: pid {h['pid']} {h['held_sec'] // 60}m  {h.get('label', '')}")
    for w in st["waiting"]:
        p = _PNAME.get(int(w.get("priority", 1)), "P?")
        lines.append(f"  queued {p}: pid {w['pid']} {w['waited_sec']}s  {w.get('label', '')}")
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
            over = " OVER" if s.get("max_hold_min") and mins >= s["max_hold_min"] else ""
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
    return run_in_slot(root, args.kind, cmd, priority=args.priority, label=args.label or "",
                       wait_max=args.wait_max, max_hold=(args.max_hold * 60 if args.max_hold else None))


def _cmd_status(args) -> int:
    st = status(repo_root())
    mst = machine_status()
    if args.json:
        print(json.dumps({**st, "machine_gates": mst}, indent=2))
        return 0
    print("\n".join(status_lines(st) + machine_lines(mst)))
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
    ss = p.add_subparsers(dest="slot_cmd", metavar="<run|status|spare>")
    r = ss.add_parser("run", help="wait for a slot, run the command, free the slot")
    r.add_argument("--kind", choices=KINDS, default="heavy")
    r.add_argument("--priority", type=int, default=0, help="higher goes first (default 0)")
    r.add_argument("--label", default="", help="shown in `ak slot status` (e.g. the ticket)")
    r.add_argument("--wait-max", type=float, default=None, help="give up after N seconds (exit 125)")
    r.add_argument("--max-hold", type=float, default=None, help="minutes before the command is stopped")
    r.add_argument("cmd", nargs="+", help="-- command and args")
    r.set_defaults(func=_cmd_run)
    s = ss.add_parser("status", help="who holds and who waits")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=_cmd_status)
    sp = ss.add_parser("spare", help="never stop this holder for holding long (no pid: list the spared)")
    sp.add_argument("pid", type=int, nargs="?")
    sp.add_argument("--off", action="store_true", help="take it off the list")
    sp.add_argument("--note", default="", help="why (kept beside the pid)")
    sp.set_defaults(func=_cmd_spare)
    p.set_defaults(func=lambda a: (p.print_help(), 0)[1])
