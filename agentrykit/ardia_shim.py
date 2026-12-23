"""The `ardia` on a kit chat's PATH (<state>/bin/ardia, launch.ensure_shim). It runs the real ardia and, when
the Ardia app refuses the connection because too many programs connect at once (nothing ran yet), waits 5-20 s and
tries again, at most RETRIES times. Any other outcome passes through unchanged. AK_ARDIA_RETRY_SLEEP=<s>: a fixed
wait (tests)."""
from __future__ import annotations

import os
import random
import subprocess
import sys
import time

RETRIES = 4
BUSY = ("Too many programs are connected to Ardia", "didn't let this program control it")
MARK = b"# written by agentrykit launch"   # line 2 of every shim launch.ensure_shim writes


def is_shim(p: str) -> bool:
    try:
        with open(p, "rb") as f:
            return MARK in f.read(200)
    except OSError:
        return False


def real_ardia(skip: str) -> str:
    """The first `ardia` on PATH that is no kit's shim (two projects' shims called each other forever);
    /usr/bin/ardia when none."""
    skip = os.path.realpath(skip) if skip else ""
    for d in os.environ.get("PATH", "").split(os.pathsep):
        p = os.path.join(d, "ardia")
        if d and os.path.realpath(d) != skip and os.path.isfile(p) and os.access(p, os.X_OK) \
                and not is_shim(p):
            return p
    return "/usr/bin/ardia"


def main(argv: list[str]) -> int:
    cmd = [real_ardia(os.environ.get("AK_ARDIA_SHIM", "")), *argv]
    data = None if sys.stdin is None or sys.stdin.isatty() else sys.stdin.buffer.read()   # replayable heredocs
    if not os.access(cmd[0], os.X_OK):
        print("ardia: the Ardia browser is not installed here. Turn the add-on off with "
              "`ak setup --browser none`, or install Ardia.", file=sys.stderr)
        return 127
    for n in range(RETRIES + 1):
        r = subprocess.run(cmd, input=data, stdin=None if data is not None else sys.stdin,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        text = (r.stdout + r.stderr).decode(errors="replace")
        if r.returncode == 0 or n == RETRIES or not any(b in text for b in BUSY):
            break
        fixed = os.environ.get("AK_ARDIA_RETRY_SLEEP")
        time.sleep(float(fixed) if fixed else random.uniform(5, 20))
    sys.stdout.buffer.write(r.stdout)
    sys.stdout.buffer.flush()
    sys.stderr.buffer.write(r.stderr)
    sys.stderr.buffer.flush()
    return r.returncode


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
