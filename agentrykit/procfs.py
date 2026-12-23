"""What the kit reads about a process, on Linux and macOS. Linux: the /proc files, as they are. Elsewhere there is no
/proc, so `read` builds the same bytes from `ps` (and `lsof` for the folder): callers parse one format.

Limits without /proc: arguments that hold spaces come back split, and macOS shows the environment of the person's own
processes only (never of Apple's protected programs). A pid that is not there raises OSError on both.
"""
from __future__ import annotations

import os
import re
import subprocess

HAS_PROC = os.path.isdir("/proc/self")
_ENV_START = re.compile(r" (?=[A-Za-z_][A-Za-z0-9_]*=)")


def _ps(pid, *args: str) -> str:
    try:
        r = subprocess.run(["ps", *args, "-p", str(int(pid))], capture_output=True, text=True, errors="replace",
                           timeout=10)
    except (subprocess.SubprocessError, ValueError) as e:
        raise OSError(f"ps: {e}") from None
    if r.returncode != 0 or not r.stdout.strip():
        raise ProcessLookupError(f"no process {pid}")
    return r.stdout.rstrip("\n")


def _environ(pid) -> bytes:
    args = _ps(pid, "-ww", "-o", "command=")
    both = _ps(pid, "-E", "-ww", "-o", "command=")          # the arguments, then NAME=value ...
    rest = both[len(args):] if both.startswith(args) else ""
    env = b"".join(kv.strip().encode() + b"\0" for kv in _ENV_START.split(rest) if "=" in kv)
    if not env:
        raise PermissionError(f"the environment of {pid} is not shown")
    return env


def read(pid, name: str) -> bytes:
    """/proc/<pid>/<name> for name = cmdline, environ, comm or stat (only pid, name, state, ppid and, as utime, all CPU time
    are real without /proc; the later fields are 0)."""
    if HAS_PROC:
        with open(f"/proc/{pid}/{name}", "rb") as f:
            return f.read()
    if name == "cmdline":
        return _ps(pid, "-ww", "-o", "command=").replace(" ", "\0").encode() + b"\0"
    if name == "environ":
        return _environ(pid)
    if name == "comm":
        return os.path.basename(_ps(pid, "-o", "comm=").strip()).encode() + b"\n"
    if name == "stat":              # one -o per column: BSD ps takes everything after the first "=" as its header
        ppid, state, used = _ps(pid, "-o", "ppid=", "-o", "state=", "-o", "time=").split()[:3]
        comm = os.path.basename(_ps(pid, "-o", "comm=").strip())
        ticks = int(_seconds(used) * os.sysconf("SC_CLK_TCK"))
        return f"{pid} ({comm}) {state[0]} {ppid} {'0 ' * 9}{ticks} {'0 ' * 38}".encode()
    raise FileNotFoundError(name)


def text(pid, name: str) -> str:
    return read(pid, name).decode(errors="replace")


def cwd(pid) -> str:
    """The folder a process runs in."""
    if HAS_PROC:
        return os.readlink(f"/proc/{pid}/cwd")
    try:
        r = subprocess.run(["lsof", "-a", "-p", str(int(pid)), "-d", "cwd", "-Fn"], capture_output=True, text=True,
                           timeout=10)
    except (subprocess.SubprocessError, ValueError) as e:
        raise OSError(f"lsof: {e}") from None
    for line in r.stdout.splitlines():
        if line.startswith("n"):
            return line[1:]
    raise ProcessLookupError(f"no process {pid}")


def alive(pid) -> bool:
    if HAS_PROC:
        return os.path.exists(f"/proc/{pid}")
    try:
        os.kill(int(pid), 0)
    except PermissionError:
        return True
    except (OSError, ValueError):
        return False
    return True


def parents() -> dict[int, int]:
    """pid -> parent pid of every process."""
    out = {}
    if HAS_PROC:
        for d in filter(str.isdigit, os.listdir("/proc")):
            try:
                out[int(d)] = int(text(d, "stat").rsplit(")", 1)[1].split()[1])
            except (OSError, ValueError, IndexError):
                continue
        return out
    try:
        r = subprocess.run(["ps", "-A", "-o", "pid=", "-o", "ppid="], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return out
    for line in r.stdout.splitlines():
        pid, _, ppid = line.strip().partition(" ")
        if pid.isdigit() and ppid.strip().isdigit():
            out[int(pid)] = int(ppid)
    return out


def _seconds(clock: str) -> float:
    """What ps prints for a time: [[dd-]hh:]mm:ss, on macOS with hundredths."""
    days, _, clock = clock.strip().rpartition("-")
    secs = 0.0
    for part in clock.split(":"):
        secs = secs * 60 + float(part)
    return secs + int(days or 0) * 86400


def age(pid) -> float:
    """Seconds since a process started."""
    if HAS_PROC:
        start = int(text(pid, "stat").rsplit(")", 1)[1].split()[19]) / os.sysconf("SC_CLK_TCK")
        with open("/proc/uptime") as f:
            return float(f.read().split()[0]) - start
    return _seconds(_ps(pid, "-o", "etime="))
