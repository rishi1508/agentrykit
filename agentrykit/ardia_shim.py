"""The `ardia` on a kit chat's PATH (<state>/bin/ardia, launch.ensure_shim). It runs the real ardia and, when
the Ardia app refuses the connection because too many programs connect at once (nothing ran yet), waits 5-20 s and
tries again, at most RETRIES times. Any other outcome passes through unchanged. Two things it adds: it refuses what puts a
tab in front in the owner's own window, and gives `ardia browse` the UTF-8 locale it asks for. AK_ARDIA_RETRY_SLEEP=<s>: a fixed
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


# Ardia put the tab of `browse window new` into the window the owner was looking at; --show does that by design.
IN_FRONT = """ardia: not run: `{what}` can put a tab in front in the owner's own window. For a picture:
- a local page of ours (localhost, 127.0.0.1): the browser without a window, any number of pictures (add the --config this machine's guide names):
  playwright-cli -s=<ticket> open <url>; playwright-cli -s=<ticket> resize 1280 800; playwright-cli -s=<ticket> screenshot --filename=a.png; playwright-cli -s=<ticket> close
- a site that needs the owner's sign-in: a hidden tab, a new one for each picture:
  ardia browse script --close --timeout 25s -e "return await withTab('<url>', async p => {{ await p.wait(1500); return (await p.screenshot({{format:'png'}})).path; }})"
  No answer: the owner's window is covered and Ardia draws nothing. Read the page's text instead, or try later; never bring it to the front.
Clicks in a hidden tab: p.evaluate(() => document.querySelector('…').click()). Only when the owner asked to see the page: AK_ARDIA_SHOW=1 ardia …"""
READS_STDIN = {"script", "repl", "batch", "flow"}


def in_front(argv: list[str]) -> str:
    """The part of a `browse` command that shows a tab in the owner's window ("" = none)."""
    if argv[:1] != ["browse"] or "--help" in argv or os.environ.get("AK_ARDIA_SHOW") == "1":
        return ""
    if any(argv[i:i + 2] == ["window", "new"] for i in range(1, len(argv))):
        return "browse window new"
    return "--show" if "--show" in argv else ""


def reads_stdin(argv: list[str]) -> bool:
    """Whether the command may want our stdin. The others get none, so a shell's `while read` loop keeps its lines."""
    return argv[:1] != ["browse"] or bool(READS_STDIN & set(argv)) or any(a == "-" or "stdin" in a for a in argv)


def main(argv: list[str]) -> int:
    if what := in_front(argv):
        print(IN_FRONT.format(what=what), file=sys.stderr)
        return 2
    if "UTF-8" not in (os.environ.get("LC_ALL") or os.environ.get("LANG") or "").upper().replace("UTF8", "UTF-8"):
        os.environ["LC_ALL"] = "C.UTF-8"
    cmd = [real_ardia(os.environ.get("AK_ARDIA_SHIM", "")), *argv]
    if not os.access(cmd[0], os.X_OK):
        print("ardia: the Ardia browser is not installed here. Turn the add-on off with "
              "`ak setup --browser none`, or install Ardia.", file=sys.stderr)
        return 127
    wants = reads_stdin(argv)
    given = Stdin(sys.stdin.fileno()) if wants and sys.stdin is not None and not sys.stdin.isatty() else None
    for n in range(RETRIES + 1):
        r = subprocess.Popen(cmd, stdin=subprocess.PIPE if given else sys.stdin if wants else subprocess.DEVNULL,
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
