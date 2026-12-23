"""The `ardia` on a kit chat's PATH (<state>/bin/ardia, launch.ensure_shim). It runs the real ardia and, when
the Ardia app refuses the connection because too many programs connect at once (nothing ran yet), waits 5-20 s and
tries again, at most RETRIES times. Any other outcome passes through unchanged. AK_ARDIA_RETRY_SLEEP=<s>: a fixed
wait (tests)."""
from __future__ import annotations

import os
import random
import subprocess
import sys
import threading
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


class Stdin:
    """Our stdin, passed on as it arrives and kept, so a retry gets it from the start. Never waits for its end: many
    callers leave a pipe open, and only ardia knows whether a command reads it."""

    def __init__(self, fd: int):
        self.fd, self.chunks, self.ended, self.more = fd, [], False, threading.Condition()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        while True:
            try:
                b = os.read(self.fd, 65536)
            except OSError:
                b = b""
            with self.more:
                self.chunks.append(b)
                self.ended = not b
                self.more.notify_all()
            if not b:
                return

    def feed(self, pipe) -> None:
        threading.Thread(target=self._write, args=(pipe,), daemon=True).start()

    def _write(self, pipe) -> None:
        n = 0
        try:
            with pipe:
                while True:
                    with self.more:
                        self.more.wait_for(lambda: len(self.chunks) > n or self.ended)
                        if len(self.chunks) <= n:
                            return
                        b = self.chunks[n]
                    n += 1
                    pipe.write(b)
                    pipe.flush()
        except OSError:
            pass   # ardia ended without reading it all


def main(argv: list[str]) -> int:
    cmd = [real_ardia(os.environ.get("AK_ARDIA_SHIM", "")), *argv]
    if not os.access(cmd[0], os.X_OK):
        print("ardia: the Ardia browser is not installed here. Turn the add-on off with "
              "`ak setup --browser none`, or install Ardia.", file=sys.stderr)
        return 127
    given = None if sys.stdin is None or sys.stdin.isatty() else Stdin(sys.stdin.fileno())
    for n in range(RETRIES + 1):
        r = subprocess.Popen(cmd, stdin=subprocess.PIPE if given else sys.stdin,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if given:
            given.feed(r.stdin)
            r.stdin = None   # the feeder's now; communicate() would close it
        out, err = r.communicate()
        text = (out + err).decode(errors="replace")
        if r.returncode == 0 or n == RETRIES or not any(b in text for b in BUSY):
            break
        fixed = os.environ.get("AK_ARDIA_RETRY_SLEEP")
        time.sleep(float(fixed) if fixed else random.uniform(5, 20))
    sys.stdout.buffer.write(out)
    sys.stdout.buffer.flush()
    sys.stderr.buffer.write(err)
    sys.stderr.buffer.flush()
    return r.returncode


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
