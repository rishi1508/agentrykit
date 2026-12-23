"""A ticket's diff for a human: coloured on a terminal, through a pager when it is longer than the
screen, plain text into a pipe. Used by `ak review` and `ak do`."""
from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path


def branch_for(root: Path, t: dict) -> str:
    """The ticket's branch if it exists in this repo, else ""."""
    from agentrykit._ccommon import ticket_branch
    br = str(t.get("branch") or ticket_branch(t["id"]))
    ok = subprocess.run(["git", "-C", str(root), "rev-parse", "--verify", "--quiet", f"{br}^{{commit}}"],
                        capture_output=True)
    return br if ok.returncode == 0 else ""


def text(cwd: Path, base: str, head: str = "HEAD", colour: bool = False) -> str:
    """Summary (files and line counts) then the full diff of `head` since it left `base`."""
    opts = ["-c", f"color.ui={'always' if colour else 'never'}", "--no-pager"]
    out = []
    rng = f"{base}...{head}"     # after --end-of-options: a main_branch of "--output=x" is a revision, not an option
    for args in (["diff", "--stat", "--end-of-options", rng], ["diff", "--end-of-options", rng]):
        r = subprocess.run(["git", *opts, *args], cwd=cwd, capture_output=True, text=True, errors="replace")
        if r.returncode != 0:
            raise RuntimeError(r.stderr.strip() or f"git diff {base}...{head} failed")
        out.append(r.stdout)
    return "\n".join(x.rstrip("\n") for x in out if x.strip()) + ("\n" if any(x.strip() for x in out) else "")


def _pipe(argv: list[str], body: str) -> int:
    try:
        return subprocess.run(argv, input=body, text=True).returncode
    except FileNotFoundError:
        return 127


def show(body: str, out=None, *, pager: bool = True, height: int | None = None, run=_pipe, env=None) -> None:
    """Print `body`; on a terminal, when it is longer than the screen, hand it to $PAGER (default less)."""
    out = out or sys.stdout
    env = os.environ if env is None else env
    height = height or shutil.get_terminal_size().lines
    tty = bool(getattr(out, "isatty", lambda: False)())
    if pager and tty and body.count("\n") > height - 2:
        argv = shlex.split(env.get("PAGER") or "less")
        if argv and argv[0] == "less":
            argv += [x for x in ("-R", "-F", "-X") if x not in argv]   # colours, quit if short, keep the text
        out.flush()
        if argv and shutil.which(argv[0]) or run is not _pipe:
            if run(argv, body) != 127:
                return
    out.write(body)
    out.flush()
