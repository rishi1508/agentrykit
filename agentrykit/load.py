"""What the computer is busy with: tests and builds, chats, AgentryKit itself, other programs, free. `ak load` prints it; Home's side pane and
the Status tab draw it.

One reading serves every pane: `read()` returns the shared file and only refreshes it when it is old and nobody else is
doing so. Nothing runs while nobody looks.

Linux: tmux gives every pane a cgroup of its own, and whatever a chat starts stays in it, also when the program that
started it has ended. The kernel counts each page of memory once there. AgentryKit = every cgroup with a process that
carries the kit's variables, the kit's own services, and containers whose compose folder lies in a project.
Where panes have no cgroup of their own (macOS, an older tmux), processes are read one by one, once a minute; `note`
says what that cannot see. "Other programs" is always the rest of what is in use, so the parts make up the whole.
"Tests and builds" are the runs that go through `ak slot run` or a merge's gate (slots.own_share gives each a cgroup),
a project's own background services,
and heavy work beside the queue once the ticker has moved it (offqueue); before that it counts with its chat.
Memory that only holds cached files counts as free."""
from __future__ import annotations

import fcntl
import json
import os
import re
import subprocess
import time
from pathlib import Path

from agentrykit import procfs

EVERY, EVERY_SLOW, OTHERS_EVERY = 10, 60, 60     # s between readings: cgroups, processes one by one, the other programs
OLD = 180                                        # s after which an earlier reading says nothing about the CPU now
CG = "/sys/fs/cgroup"
KIT = "AgentryKit itself"
TESTS, HELPERS = "tests and builds", "panes and helpers"
PARTS = ("tests", "chats", "kit", "other", "free")
NAMES = {"tests": "Tests and builds", "chats": "Chats", "kit": KIT, "other": "Other programs", "free": "Free"}
_VARS = (b"AGENTRYKIT_ROOT=", b"AGENTRYKIT_STATE_DIR=", b"AGENTRYKIT_NAME=", b"AGENTRYKIT_ROLE=")


def _file() -> Path:
    from agentrykit import home as H
    return H.home_dir() / "load.json"


# ---------------------------------------------------------------- whose it is
def _projects() -> list[tuple[str, str, str]]:
    from agentrykit import registry as R
    try:
        return [(p.name, p.key, str(p.root)) for p in R.load()]
    except (OSError, R.RegistryError):
        return []


def _project_of(folder: str, projects) -> str:
    return next((n for n, _, r in projects if folder == r or folder.startswith(r + "/")), "")


def owner(env: dict[str, str], projects) -> list[str] | None:
    """[project, chat] from a process's variables; None: not the kit's."""
    if not any(k[:-1].decode() in env for k in _VARS):
        return None
    state = os.path.basename(env.get("AGENTRYKIT_STATE_DIR", "").rstrip("/"))
    root = env.get("AGENTRYKIT_ROOT", "")
    name = next((n for n, k, _ in projects if k == state), "") or _project_of(root, projects)
    chat = env.get("AGENTRYKIT_NAME") or env.get("AGENTRYKIT_ROLE") or ""
    if not name:
        name = "Home" if state == "_home" or not root else os.path.basename(root.rstrip("/"))
    return [name, chat or HELPERS]


def _env(raw: bytes) -> dict[str, str]:
    return {k: v for k, _, v in (x.partition("=") for x in raw.decode(errors="replace").split("\0"))
            if k.startswith("AGENTRYKIT_")}


# ---------------------------------------------------------------- the whole machine, Linux
def _meminfo() -> dict[str, int]:
    with open("/proc/meminfo") as f:
        return {k: int(v.split()[0]) * 1024 for k, _, v in (ln.partition(":") for ln in f)}


def _cpu_ticks() -> tuple[int, int]:
    """(busy, all) ticks since the start."""
    with open("/proc/stat") as f:
        t = [int(x) for x in f.readline().split()[1:9]]
    return sum(t) - t[3] - t[4], sum(t)


# ---------------------------------------------------------------- by cgroup
def _text(f: str) -> str:
    with open(f) as fh:
        return fh.read()


def _cg_mem(d: str) -> int:
    """What the cgroup really holds: programs' memory, shared and in-memory files, the kernel's for it; no file cache."""
    st = dict(ln.split() for ln in _text(f"{d}/memory.stat").splitlines())
    n = lambda k: int(st.get(k, 0))  # noqa: E731
    return n("anon") + n("shmem") + max(0, n("kernel") - n("slab_reclaimable"))


def _cg_cpu(d: str) -> int:
    return int(_text(f"{d}/cpu.stat").split(None, 2)[1])              # usage_usec


def app_slice() -> str:
    uid = os.getuid()
    return f"user.slice/user-{uid}.slice/user@{uid}.service/app.slice"


def _cgroups() -> list[str]:
    """The cgroups (from CG on) that can hold a chat or something it started: this user's apps and services, and containers."""
    out, todo = [], [app_slice()]
    while todo:
        k = todo.pop()
        try:
            for e in os.scandir(f"{CG}/{k}"):
                if e.is_dir(follow_symlinks=False):
                    (todo if e.name.endswith(".slice") else out).append(f"{k}/{e.name}")
        except OSError:
            continue
    try:
        out += [f"system.slice/{n}" for n in os.listdir(f"{CG}/system.slice") if n.startswith("docker-") and n.endswith(".scope")]
    except OSError:
        pass
    return out


def _container(cid: str, projects) -> list[str] | None:
    fmt = '{{.Name}}|{{index .Config.Labels "com.docker.compose.project.working_dir"}}|{{index .Config.Labels "devcontainer.local_folder"}}'
    try:
        r = subprocess.run(["docker", "inspect", "-f", fmt, cid], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    name, _, folders = r.stdout.strip().partition("|")
    p = next((p for p in (_project_of(f, projects) for f in folders.split("|") if f) if p), "")
    return [p, f"container {name.strip('/')}"] if p else None


def _service(name: str, pid: str, projects) -> str:
    """The project a background service of the user belongs to: named after it, or its main program runs in its folder or
    a worktree of it. The service manager starts it, so it has no variables of the kit."""
    unit = name.removesuffix(".service").lower()
    if p := next((n for n, _, _ in projects if unit == n.lower() or unit.startswith(n.lower() + "-")), ""):
        return p
    near = projects + [(n, k, r + "-wt") for n, k, r in projects]
    try:
        argv = procfs.read(pid, "cmdline").decode(errors="replace").split("\0")[:2]        # the program and its script
    except OSError:
        argv = []
    try:
        argv.append(os.readlink(f"/proc/{pid}/cwd"))
    except OSError:
        pass
    return next((p for p in (_project_of(a, near) for a in argv) if p), "")


def _whose(k: str, projects) -> list[str] | None:
    name = os.path.basename(k)
    if name.startswith("docker-"):
        return _container(name[7:-6], projects)
    from agentrykit.slots import TESTS_SCOPE
    tests = name.startswith(TESTS_SCOPE)
    if name.startswith("agentrykit") and not tests:
        return [KIT, name.rsplit(".", 1)[0]]
    pane = name.startswith("tmux-spawn-")
    try:
        pids = _text(f"{CG}/{k}/cgroup.procs").split()
        if not pane and pids:           # a browser of the owner's stays theirs, also with an agent's program inside
            pids = [min(pids, key=lambda p: int(procfs.text(p, "stat").rsplit(")", 1)[1].split()[19]))]
    except (OSError, ValueError, IndexError):
        return None
    if name.endswith(".service") and pids and (p := _service(name, pids[0], projects)):
        return [p, TESTS]
    for pid in pids[:12]:
        try:
            raw = procfs.read(pid, "environ")
            if any(v in raw for v in _VARS) and (who := owner(_env(raw), projects)):
                return [who[0], TESTS] if tests else who
            if pane and b"agentrykit" in procfs.read(pid, "cmdline"):
                return [KIT, "panes"]
        except OSError:
            continue
    return ["Home", TESTS] if tests else None


def _by_cgroup(prev: dict, now: float, projects) -> dict | None:
    """{who: {cgroup: [project, chat] or None}, use: {cgroup: [memory, usec]}}; None: panes have no cgroup here."""
    dirs = _cgroups()
    if not any("/tmux-spawn-" in k for k in dirs):
        return None
    known, who, use = prev.get("who") or {}, {}, {}
    again = now - float(prev.get("looked") or 0) >= OTHERS_EVERY          # a pane gets its variables a moment after it starts
    looked = now if again else prev.get("looked")
    for k in dirs:
        w = known.get(k)
        if w is None and (k not in known or (again and "/docker-" not in k) or "/tmux-spawn-" in k):
            w = _whose(k, projects)
        who[k] = w
        if w:
            try:
                use[k] = [_cg_mem(f"{CG}/{k}"), _cg_cpu(f"{CG}/{k}")]
            except (OSError, ValueError, IndexError):
                who.pop(k)
    return {"who": who, "use": use, "looked": looked}


def _others(mine: set[str]) -> dict[str, list[int]]:
    """{program: [memory, usec]} of every cgroup that is not AgentryKit's."""
    out: dict[str, list[int]] = {}
    for top, dirs, files in os.walk(CG):
        k = os.path.relpath(top, CG)
        if k in mine:
            dirs.clear()
            continue
        if k == "." or "memory.stat" not in files:
            continue
        try:
            with open(top + "/cgroup.procs") as f:
                pid = f.readline().strip()
            if not pid:
                continue
            m, c = _cg_mem(top), _cg_cpu(top)
            name = (re.sub(r"\.(?:service|scope)$", "", os.path.basename(top)) if top.endswith(".service") else
                    procfs.text(pid, "comm").strip())
        except (OSError, ValueError, IndexError):
            continue
        name = re.sub(r"^snap\.|@.*$", "", name.replace("org.gnome.", "gnome "))
        u = out.setdefault(name, [0, 0])
        u[0], u[1] = u[0] + m, u[1] + c
    return out


# ---------------------------------------------------------------- process by process
def _pss(pid) -> int:
    with open(f"/proc/{pid}/smaps_rollup") as f:
        return next(int(ln.split()[1]) * 1024 for ln in f if ln.startswith("Pss:"))


def _procs_linux(projects) -> tuple[dict, dict]:
    """({pid: (parent, [project, chat] or None)}, {pid: CPU usec with its ended children})."""
    tick, tree, cpu = 1_000_000 // os.sysconf("SC_CLK_TCK"), {}, {}
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            f = procfs.text(pid, "stat").rsplit(")", 1)[1].split()
        except (OSError, IndexError):
            continue
        try:
            who = owner(_env(procfs.read(pid, "environ")), projects)
        except OSError:
            who = None
        tree[int(pid)] = (int(f[1]), who)
        cpu[int(pid)] = sum(map(int, f[11:15])) * tick
    return tree, cpu


def _owned(tree: dict) -> dict[int, list[str]]:
    """Every process of the kit: by its own variables, else by those of the program that started it."""
    out = {}
    for pid in tree:
        p, seen = pid, set()
        while p in tree and p not in seen:
            if tree[p][1]:
                out[pid] = tree[p][1]
                break
            seen.add(p)
            p = tree[p][0]
    return out


def _by_process(projects) -> dict:
    tree, cpu = _procs_linux(projects)
    use: dict[str, list[int]] = {}
    who = {}
    for pid, w in _owned(tree).items():
        k = "\t".join(w)
        u = use.setdefault(k, [0, 0])
        who[k] = w
        u[1] += cpu[pid]
        try:
            u[0] += _pss(pid)
        except (OSError, StopIteration, ValueError):
            continue
    return {"who": who, "use": use}


# ---------------------------------------------------------------- macOS
def _out(*argv: str, timeout: float = 20) -> str:
    return subprocess.run(argv, capture_output=True, text=True, errors="replace", timeout=timeout,
                          env={**os.environ, "LC_ALL": "C"}).stdout


def _mac_whole() -> tuple[int, int]:
    """(memory, in use): used as Activity Monitor counts it, so without cached files."""
    total, vm = int(_out("sysctl", "-n", "hw.memsize")), _out("vm_stat")
    page = int(re.search(r"page size of (\d+)", vm)[1])
    n = {k.strip().strip('"'): int(v) for k, v in re.findall(r"^(.+?):\s+(\d+)\.?$", vm, re.M)}
    used = (n["Anonymous pages"] - n.get("Pages purgeable", 0) + n["Pages wired down"] + n["Pages occupied by compressor"]) * page
    return total, max(0, min(total, used))


_UNIT = {"B": 1, "K": 1 << 10, "M": 1 << 20, "G": 1 << 30}


def _mac_procs(projects) -> tuple[dict, dict[int, float], dict[int, int]]:
    """(tree as in _procs_linux, {pid: % of one core}, {pid: memory footprint, shared libraries not counted again})."""
    tree, cpu, mem = {}, {}, {}
    for ln in _out("ps", "-A", "-E", "-ww", "-o", "pid=,ppid=,pcpu=,command=").splitlines():
        m = re.match(r"\s*(\d+)\s+(\d+)\s+([\d.]+)\s(.*)", ln)
        if m:
            env = {k: v.strip() for k, v in re.findall(r" (AGENTRYKIT_\w+)=(.*?)(?= [A-Za-z_][A-Za-z0-9_]*=|$)", m[4])}
            tree[int(m[1])] = (int(m[2]), owner(env, projects))
            cpu[int(m[1])] = float(m[3])
    for pid, v, unit in re.findall(r"^\s*(\d+)\s+(\d+(?:\.\d+)?)([BKMG])[+-]?\s*$", _out("top", "-l", "1", "-stats", "pid,mem"), re.M):
        mem[int(pid)] = int(float(v) * _UNIT[unit])
    return tree, cpu, mem


# ---------------------------------------------------------------- one reading
def part(who) -> str:
    """Which of the kit's three parts a [project, chat] belongs to."""
    return "tests" if who[1] == TESTS else "kit" if who[0] == KIT or who[1] == HELPERS else "chats"


def _split(rows, busy: float, whole: float) -> dict:
    """`rows`: ([project, chat], amount). More than is in use is never shown: the three are scaled down to it."""
    busy, mine = max(0.0, min(whole, busy)), dict.fromkeys(PARTS[:3], 0.0)
    for who, n in rows:
        mine[part(who)] += n
    if (s := sum(mine.values())) > busy:
        mine = {k: v * busy / s for k, v in mine.items()}
    return {**mine, "other": max(0.0, busy - sum(mine.values())), "free": whole - busy}


def sample(prev: dict | None = None, now: float | None = None) -> dict:
    """{at, mem: {tests, chats, kit, other, free, total} bytes, cpu: the same in % of the machine or None (no earlier reading),
    users: [{project, chat, mem, cpu}], others: [{name, mem, cpu}], every, note}."""
    now, prev, projects = now or time.time(), prev or {}, _projects()
    if not procfs.HAS_PROC:
        return _sample_mac(now, projects)
    mi = _meminfo()
    total, used = mi["MemTotal"], mi["MemTotal"] - mi["MemAvailable"]
    busy, ticks = _cpu_ticks()
    raw = _by_cgroup(prev.get("raw") or {}, now, projects) if os.path.exists(f"{CG}/cgroup.controllers") else None
    d = {"at": now, "every": EVERY if raw else EVERY_SLOW, "note": "" if raw else
         "Read process by process, once a minute: short jobs between two readings may count as other programs."}
    raw = raw or _by_process(projects)
    raw.update(busy=busy, ticks=ticks, how=d["every"])
    old = prev.get("raw") or {}
    fresh = old.get("how") == raw["how"] and 0 < now - float(prev.get("at") or 0) < OLD and ticks > old.get("ticks", ticks)
    # usec of a cgroup → % of the whole machine; one that is new since the last reading counts from 0
    span = (ticks - old["ticks"]) * 1_000_000 / os.sysconf("SC_CLK_TCK") if fresh else 0
    pct = lambda new, before: 100 * max(0, new - before) / span if fresh else None  # noqa: E731
    use, was, rows = raw["use"], old.get("use") or {}, {}
    for k, (m, c) in use.items():
        r = rows.setdefault(tuple(raw["who"][k]), [0, 0.0])
        r[0] += m
        r[1] += pct(c, was.get(k, [0, 0])[1]) or 0
    d["mem"] = {**_split([(w, r[0]) for w, r in rows.items()], used, total), "total": total}
    d["cpu"] = _split([(w, r[1]) for w, r in rows.items()], 100 * (busy - old["busy"]) / (ticks - old["ticks"]), 100) if fresh else None
    d["users"] = sorted(({"project": p, "chat": c, "mem": m, "cpu": u if fresh else None} for (p, c), (m, u) in rows.items()),
                        key=lambda r: -r["mem"])
    d["swap"] = mi.get("SwapTotal", 0) - mi.get("SwapFree", 0)
    d["raw"] = raw
    d["others"], raw["others"], raw["others_at"] = prev.get("others") or [], old.get("others") or {}, old.get("others_at") or 0
    if d["every"] == EVERY and now - raw["others_at"] >= OTHERS_EVERY:
        new, gone = _others(set(use)), now - raw["others_at"]
        cores = os.cpu_count() or 1
        d["others"] = sorted(({"name": n, "mem": m, "cpu": 100 * max(0, c - raw["others"][n][1]) / (gone * 1e6 * cores)
                               if gone < OLD and n in raw["others"] else None} for n, (m, c) in new.items()),
                             key=lambda r: -r["mem"])[:12]
        raw["others"], raw["others_at"] = new, now
    return d


def _sample_mac(now: float, projects) -> dict:
    total, used = _mac_whole()
    tree, cpu, mem = _mac_procs(projects)
    cores, mine, rows = os.cpu_count() or 1, _owned(tree), {}
    for pid, w in mine.items():
        r = rows.setdefault(tuple(w), [0, 0.0])
        r[0] += mem.get(pid, 0)
        r[1] += cpu[pid] / cores
    return {"at": now, "every": EVERY_SLOW, "raw": {}, "others": [], "swap": 0,
            "note": "macOS: CPU is the system's own average of about a minute; containers count as other programs.",
            "mem": {**_split([(w, r[0]) for w, r in rows.items()], used, total), "total": total},
            "cpu": _split([(w, r[1]) for w, r in rows.items()], sum(cpu.values()) / cores, 100),
            "users": sorted(({"project": p, "chat": c, "mem": m, "cpu": u} for (p, c), (m, u) in rows.items()),
                            key=lambda r: -r["mem"])}


def read(now: float | None = None) -> dict | None:
    """The shared reading, refreshed when it is due and no other pane is at it; None: none yet, or it cannot be read."""
    f, now = _file(), now or time.time()

    def stored() -> dict:
        try:
            d = json.loads(f.read_text())
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}
    d = stored()
    if not 0 <= now - float(d.get("at") or 0) < float(d.get("every") or 0):
        try:
            f.parent.mkdir(parents=True, exist_ok=True)
            with open(f.with_suffix(".lock"), "w") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                d = stored()
                if not 0 <= now - float(d.get("at") or 0) < float(d.get("every") or 0):
                    from agentrykit.util import atomic_write
                    d = sample(d, now)
                    atomic_write(f, json.dumps(d))
        except BlockingIOError:
            pass                                        # another pane reads now
        except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError):
            pass                                        # what cannot be read is said as "not known", never guessed
    return d if d.get("mem") and now - float(d["at"]) < OLD else None


# ---------------------------------------------------------------- the largest chat (memguard's early warning)
def _program(pid) -> str:
    """What a process is called: its program, or for node, python and java what runs in it."""
    argv = [a for a in procfs.read(pid, "cmdline").decode(errors="replace").split("\0") if a]
    name = os.path.basename(argv[0]) if argv else ""
    if re.match(r"(node|python[\d.]*|java)\b", name):
        m = re.search(r"vitest|playwright|pytest|gradle", " ".join(argv).lower())
        script = next((a for a in argv[1:] if not a.startswith("-")), "")
        return m[0] if m else os.path.basename(script) or name
    return name


def hungriest(now: float | None = None) -> dict | None:
    """{project, root, chat, mem, program, program_mem}: the chat of a registered project that uses the most memory,
    and its largest program (all processes of that name together; "" = not known). None: no reading, or no such chat."""
    d, projects = read(now), _projects()
    roots = {n: r for n, _, r in projects}
    u = next((u for u in (d or {}).get("users", []) if u["project"] in roots), None)
    if u is None:
        return None
    use: dict[str, int] = {}
    if procfs.HAS_PROC:
        for pid, w in _owned(_procs_linux(projects)[0]).items():
            if w == [u["project"], u["chat"]]:
                try:
                    name = _program(pid)
                    use[name] = use.get(name, 0) + _pss(pid)
                except (OSError, StopIteration, ValueError):
                    continue
    use.pop("", None)
    name = max(use, key=use.get, default="")
    return {"project": u["project"], "root": roots[u["project"]], "chat": u["chat"], "mem": u["mem"],
            "program": name, "program_mem": use.get(name, 0)}


def stalled(base: str = "") -> dict | None:
    """{project, root, chat, program, share}: the kit chat whose run stalls most on memory right now, by the pressure
    the kernel keeps per group of processes; share is that group's "full" percent of the last 10 s. None: not known."""
    base = base or f"/sys/fs/cgroup/user.slice/user-{os.getuid()}.slice"
    worst, pids = 0.0, []
    for d, subs, _ in os.walk(base):
        try:
            with open(f"{d}/memory.pressure") as f:
                share = next(float(m[1]) for m in (re.match(r"full avg10=([\d.]+)", ln) for ln in f) if m)
            if share <= worst:
                if not share:
                    subs.clear()        # nothing below it stalls either
                continue
            with open(f"{d}/cgroup.procs") as f:
                here = [int(x) for x in f.read().split()]
        except (OSError, StopIteration):
            continue
        if here:
            worst, pids = share, here
    projects = _projects()
    roots = {n: r for n, _, r in projects}
    owned = _owned(_procs_linux(projects)[0]) if pids else {}
    use: dict[int, int] = {}
    for pid in pids:
        if owned.get(pid, [""])[0] in roots:
            try:
                use[pid] = _pss(pid)
            except (OSError, StopIteration, ValueError):
                continue
    if not use:
        return None
    top = max(use, key=use.__getitem__)
    project, chat = owned[top]
    try:
        name = _program(top)
    except OSError:
        name = ""
    return {"project": project, "root": roots[project], "chat": chat, "program": name, "share": worst}


# ---------------------------------------------------------------- words
def whole(parts: dict, to: int = 100) -> dict[str, int]:
    """The parts as whole numbers that add up to `to` (an older reading has no tests and chats)."""
    s = sum(parts.get(k, 0) for k in PARTS) or 1
    x = {k: parts.get(k, 0) * to / s for k in PARTS}
    out = {k: int(v) for k, v in x.items()}
    for k in sorted(x, key=lambda k: out[k] - x[k])[:to - sum(out.values())]:
        out[k] += 1
    return out


def gb(n: float) -> str:
    return f"{n / (1 << 30):.1f} GB" if n >= 0.95 * (1 << 30) else f"{n / (1 << 20):.0f} MB"


def _line(name: str, mem: int, cpu: float | None, pad: str = "  ") -> str:
    from agentrykit import term
    share = "   -" if cpu is None else f"{cpu:3.0f}%"
    return f"{pad}{term.pad(term.clip(term.clean(name), 44), 46 - len(pad))}{share}  {gb(mem):>8}"


def summary(d: dict | None) -> list[str]:
    """The parts, then per project and the largest other programs."""
    if not d:
        return ["  not read yet"]
    m, c = whole(d["mem"], round(d["mem"]["total"] / (1 << 30) * 10)), whole(d["cpu"]) if d["cpu"] else None
    out = [f"  {'':<44}{' CPU':>4}  {'memory':>8}"]
    for k, name in NAMES.items():
        name = f"Tests of {', '.join(testers(d))}" if k == "tests" and testers(d) else name
        out.append(f"  {name:<44}{'   -' if c is None else f'{c[k]:3d}%'}  {m[k] / 10:>5.1f} GB")
    per: dict[str, list] = {}
    for u in d["users"]:
        per.setdefault(u["project"], []).append(u)
    out += ["", "  By project, with its chats, tests and panes (sorted by the larger share, CPU or memory)"]
    size = lambda us: max(sum(u["mem"] for u in us) / d["mem"]["total"] * 100, sum(u["cpu"] or 0 for u in us))  # noqa: E731
    for p, us in sorted(per.items(), key=lambda x: -size(x[1])):
        out.append(_line(p, sum(u["mem"] for u in us), None if d["cpu"] is None else sum(u["cpu"] for u in us)))
    if d["others"]:
        out += ["", "  Other programs, the largest"] + [_line(o["name"], o["mem"], o["cpu"]) for o in d["others"][:5]]
    out += ["", "  Memory that only holds cached files counts as free; the system's own counts as other programs."]
    if d.get("swap", 0) > 1 << 30:
        out.append(f"  Moved out to the disk (swap): {gb(d['swap'])}.")
    return out + ([f"  {d['note']}"] if d["note"] else [])


def testers(d: dict | None) -> list[str]:
    """The projects whose tests and builds use the CPU now (or, before a second reading, hold memory), busiest first."""
    us = [u for u in (d or {}).get("users") or [] if u["chat"] == TESTS and (u["cpu"] is None or u["cpu"] >= 0.5)]
    return list(dict.fromkeys(u["project"] for u in sorted(us, key=lambda u: -(u["cpu"] or 0))))


def by_chat(d: dict | None) -> list[str]:
    """The largest chats, each with everything it started."""
    return [_line(u["chat"] if u["project"].lower() in u["chat"].lower() else f"{u['project']}: {u['chat']}", u["mem"], u["cpu"])
            for u in (d or {}).get("users", [])[:15]]


def _cmd(a) -> int:
    d = read()
    if d and d["cpu"] is None:                          # the first reading: a second one gives the CPU
        time.sleep(1.5)
        d = read(time.time() + d["every"])
    if a.json:
        print(json.dumps({k: v for k, v in d.items() if k != "raw"} if d else None))
    else:
        print("\n".join(summary(d) + (["", "  The largest chats"] + by_chat(d) if d else [])))
    return 0 if d else 1


def register(sub) -> None:
    p = sub.add_parser("load", help="CPU and memory now: tests and builds, chats, AgentryKit itself, other programs, free")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=_cmd)
