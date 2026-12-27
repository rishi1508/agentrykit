"""Heavy work that a chat started outside the queue goes behind everything else by itself.

guard.heavy_queue refuses the commands it can read; what slips through (a script, tsc, eslint, a renderer, a Gradle
daemon) is found here by its CPU use, each ticker pass: whatever a chat program started that used more than half a core
since the last pass, whatever its name, moves with all it started into one shared group, OUTSIDE, that gets a tenth of
one chat's share of CPU and disk, and gets nice 19. The nice value alone does nothing across tmux panes, each is a
cgroup with an equal share; and the job that holds the queue's slot (slots.own_share) weighs five times this whole group.
They go on running, at full speed while the machine has room; `ak load` counts them as tests.

Left alone: the chat itself and AgentryKit, what runs inside a slot or a gate, AK_HEAVY_OK, release builds, emulators,
and every program that no kit chat started. Linux with a systemd user session only."""
from __future__ import annotations

import os
import subprocess
import time

from agentrykit import load, procfs, slots

HOT = 0.5                       # cores one thing used since the last pass
NICE = 19
OUTSIDE = "app-agentrykitoutside.slice"         # one group for all of it, so ten programs weigh no more than one
WEIGHT = 10                     # a chat has 100, the slot's job slots.OWN_WEIGHT
_LEAVE = (b"AK_SLOT_KIND=", b"AK_GATE=", b"AK_MACHINE_GATE=", b"AK_HEAVY_OK=")
_RUNNERS = {"node", "python", "python3", "bash", "sh", "java", "npm", "npx", "env", "nice"}
_last: dict[str, tuple[int, float, str]] = {}     # pid -> its start, the CPU seconds it and its ended children used, its root
_panes: dict[str, int] = {}     # pane -> the CPU microseconds it had used: only a busy one is looked into
_at = 0.0


def _name(argv: list[str]) -> str:
    """What a person would call a command: "eslint", "mkt.mjs"."""
    words = [w for a in argv[:6] for w in a.split()[:3] if not w.startswith("-") and "=" not in w]
    names = [os.path.basename(w) for w in words]
    return next((n for n in names if n not in _RUNNERS), names[0] if names else "a program")[:40]


def _left(pid: str, argv: list[str]) -> bool:
    """A process that is left alone, with all it started."""
    exe = os.path.basename(argv[0]) if argv else ""
    if exe in ("claude", "tmux") or exe.startswith(("qemu-system", "emulator")) or "agentrykit" in argv[:4] or exe == "ak":
        return True
    if any("release" in a.lower() for a in argv) and any("gradle" in a.lower() for a in argv):
        return True
    raw = b"\0" + procfs.read(pid, "environ")
    return any(b"\0" + v in raw for v in _LEAVE)


def _started(pids: list[str]) -> dict[str, list[str]]:
    """Each thing the pane's chat started (a command of its shell tool, a daemon that let go) -> its processes."""
    up, start, argv = {}, {}, {}
    for p in pids:
        try:
            f = procfs.text(p, "stat").rsplit(")", 1)[1].split()
            up[p], start[p] = f[1], int(f[19])
            argv[p] = [a for a in procfs.read(p, "cmdline").decode(errors="replace").split("\0") if a]
        except (OSError, IndexError, ValueError):
            up.pop(p, None)
    chats = [p for p in up if argv.get(p) and os.path.basename(argv[p][0]) == "claude"]
    if not chats:
        return {}
    chat, above = min(chats, key=lambda p: start[p]), set()      # the first one; another inside a command is part of it
    p = up[chat]
    while p in up and p not in above:
        above.add(p)
        p = up[p]
    kids: dict[str, list[str]] = {}
    for p, q in up.items():
        kids.setdefault(q, []).append(p)
    out = {}
    for root in [p for p, q in up.items() if q == chat or q not in up and p != chat and p not in above]:
        got, todo = [], [root]
        while todo:
            q = todo.pop()
            try:
                if _left(q, argv.get(q, [])):
                    continue
            except OSError:
                continue
            got.append(q)
            todo += kids.get(q, [])
        if got:
            out[root] = got
    return out


def _used(pid: str) -> tuple[int, float]:
    """(start, CPU seconds of it and of its children that ended)."""
    f = procfs.text(pid, "stat").rsplit(")", 1)[1].split()
    return int(f[19]), sum(map(int, f[11:15])) / os.sysconf("SC_CLK_TCK")


def _busy(trees: dict[str, list[str]], secs: float, now: dict) -> list[str]:
    """The roots whose processes used more than HOT cores for `secs`. `now` gets what each has used so far."""
    spent = dict.fromkeys(trees, 0.0)
    since = (time.clock_gettime(time.CLOCK_BOOTTIME) - secs) * os.sysconf("SC_CLK_TCK")
    gone = {p for p, v in _last.items() if v[2] in trees}
    for root, pids in trees.items():
        for p in pids:
            try:
                start, cpu = _used(p)
            except (OSError, IndexError, ValueError):
                continue
            now[p] = (start, cpu, root)
            old = _last.get(p)
            gone.discard(p)
            if old and old[0] == start:
                spent[root] += cpu - old[1]
            elif start >= since:                # older and never seen: its pane was quiet till now, the next look tells
                spent[root] += cpu
    for p in gone:          # it ended: its parent's total now holds what was counted for it before
        spent[_last[p][2]] -= _last[p][1]
    return [r for r, s in spent.items() if s >= HOT * secs]


def _nice(pids: list[int]) -> bool:
    did = False
    for p in pids:
        try:
            if os.getpriority(os.PRIO_PROCESS, p) < NICE:
                os.setpriority(os.PRIO_PROCESS, p, NICE)
                did = True
        except OSError:
            continue
    return did


def _weigh() -> None:
    """The shared group's share, set once it exists (systemd makes the group with the first program in it)."""
    try:
        path = f"{load.CG}/{load.app_slice()}/{OUTSIDE}/cpu.weight"
        if not os.path.exists(path) or load._text(path).strip() != str(WEIGHT):
            subprocess.run(["systemctl", "--user", "set-property", "--runtime", OUTSIDE, f"CPUWeight={WEIGHT}",
                            f"IOWeight={WEIGHT}"], capture_output=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        pass


def _move(pids: list[int]) -> bool:
    """These running processes into the shared small group; what they start later follows them."""
    for _ in range(2):          # one that ended meanwhile makes systemd refuse them all: once more without it
        pids = [p for p in pids if os.path.exists(f"/proc/{p}")]
        if not pids:
            return False
        argv = ["busctl", "--user", "--quiet", "call", "org.freedesktop.systemd1", "/org/freedesktop/systemd1",
                "org.freedesktop.systemd1.Manager", "StartTransientUnit", "ssa(sv)a(sa(sv))",
                f"{slots.TESTS_SCOPE}{pids[0]}-{time.monotonic_ns()}.scope", "fail", "3",
                "PIDs", "au", str(len(pids)), *map(str, pids), "Slice", "s", OUTSIDE, "CollectMode", "s", "inactive-or-failed", "0"]
        try:
            if subprocess.run(argv, capture_output=True, timeout=5).returncode == 0:
                _weigh()
                return True
        except (OSError, subprocess.SubprocessError):
            return False
    return False


def tick(now: float | None = None) -> list[str]:
    """One look at the panes; a line for each thing that was moved."""
    global _at
    if not procfs.HAS_PROC or os.environ.get("AGENTRYKIT_NO_SCOPE"):
        return []
    now, did, projects, seen = now or time.monotonic(), [], None, {}
    first, secs, _at = not _at, now - _at, now
    for k in load._cgroups():
        if "/tmux-spawn-" not in k:
            continue
        try:
            used = load._cg_cpu(f"{load.CG}/{k}")
            before, _panes[k] = _panes.get(k, 0), used
            if not first and (used - before) / 1e6 < HOT * secs:
                continue
            trees = _started(load._text(f"{load.CG}/{k}/cgroup.procs").split())
        except (OSError, ValueError, IndexError):
            continue
        busy = _busy(trees, secs, seen)
        if first or secs <= 0 or not busy:
            continue
        projects = load._projects() if projects is None else projects
        who = load._whose(k, projects)
        if not who or who[0] == load.KIT:
            continue
        for root in busy:
            tree = [int(p) for p in trees[root]]
            what = _what_of(trees[root])
            niced = _nice(tree)
            if _move(tree) or niced:
                did.append(f"{who[0]}: {what} of {who[1]} runs outside the queue; it now goes behind everything else")
    _last.clear()
    _last.update(seen)
    return did


def _what_of(pids: list[str]) -> str:
    """The name of the busiest of them."""
    best, name = -1.0, "a program"
    for p in pids:
        try:
            cpu, argv = _used(p)[1], [a for a in procfs.read(p, "cmdline").decode(errors="replace").split("\0") if a]
        except (OSError, IndexError, ValueError):
            continue
        if argv and cpu > best and (n := _name(argv)):
            best, name = cpu, n
    return name
