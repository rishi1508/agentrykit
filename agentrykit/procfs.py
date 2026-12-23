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
    """/proc/<pid>/<name> for name = cmdline, environ, comm or stat (only pid, name, state and ppid are real without
    /proc; the later fields are 0)."""
    if HAS_PROC:
        with open(f"/proc/{pid}/{name}", "rb") as f:
            return f.read()
    if name == "cmdline":
        return _ps(pid, "-ww", "-o", "command=").replace(" ", "\0").encode() + b"\0"
    if name == "environ":
        return _environ(pid)
    if name == "comm":
        return os.path.basename(_ps(pid, "-o", "comm=").strip()).encode() + b"\n"
    if name == "stat":
        ppid, state = _ps(pid, "-o", "ppid=,state=").split()[:2]
        comm = os.path.basename(_ps(pid, "-o", "comm=").strip())
        return f"{pid} ({comm}) {state[0]} {ppid} {'0 ' * 48}".encode()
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


def age(pid) -> float:
    """Seconds since a process started."""
    if HAS_PROC:
        start = int(text(pid, "stat").rsplit(")", 1)[1].split()[19]) / os.sysconf("SC_CLK_TCK")
        with open("/proc/uptime") as f:
            return float(f.read().split()[0]) - start
    days, _, clock = _ps(pid, "-o", "etime=").strip().rpartition("-")       # [[dd-]hh:]mm:ss
    secs = 0
    for part in clock.split(":"):
        secs = secs * 60 + int(part)
    return float(secs + int(days or 0) * 86400)
