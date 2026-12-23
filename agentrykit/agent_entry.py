"""The ak-agent entry: what a cockpit pane runs after `sudo -n -u ak-agent`.

It takes nothing from its command line but its kind. It asks the owner's akd for the launch whose pane it runs
under, then execs claude with a fixed environment: the basics the root-owned wrapper set, the Claude
config dir from the launch, the akd socket, and the launch's AGENTRYKIT_* display names. Nothing else the
owner's shell had (SSH_AUTH_SOCK, LD_PRELOAD, tokens) reaches the chat."""
from __future__ import annotations

import os
import re
import sys
import time
from pathlib import Path

from . import akd, strict

KEEP = ("HOME", "USER", "LOGNAME", "LANG", "TERM", "PATH", "DISABLE_AUTOUPDATER")
NAME_OK = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
DISPLAY = re.compile(r"AGENTRYKIT_[A-Z_]{1,40}")
WAIT_WHY = "no launch above this process"
DEADLINE_SEC = 15.0


def _say(msg: str) -> int:
    print(f"ak-agent-entry: {msg}", file=sys.stderr)
    return 2


def main(args: list[str], *, request=akd.request, execvpe=os.execvpe, chdir=os.chdir, sleep=time.sleep,
         environ=None, is_agent=strict.is_agent_user, deadline: float = DEADLINE_SEC, is_gate=None) -> int:
    environ = os.environ if environ is None else environ
    if args[:1] == ["gate"]:            # the owner's gate run: ak-gate only, never a chat
        from . import strict_merge
        if not (is_gate or strict_merge.is_gate_user)():
            return _say(f"gate runs as {strict.GATE_USER} only")
        return strict_merge.gate_main(args[1:])
    if args[:1] != ["agent"]:
        return _say("only agent chats start here")
    if not is_agent():
        return _say(f"runs as {strict.AGENT_USER} only")
    if args[1:2] == ["repo"]:           # the owner moving a mirror or a ticket clone; no claude
        from . import clones
        return clones.agent_main(args[2:])
    owner = environ.get("AK_OWNER", "")
    if not NAME_OK.fullmatch(owner):
        return _say("no owner (start chats from the cockpit: sudo -n -u ak-agent ...)")
    sock = Path("/var/lib/agentrykit") / owner / "akd.sock"
    waited = 0.0
    while True:
        try:
            r = request({"op": "launch.get"}, sock)
        except (akd.AkdDown, OSError, ValueError) as e:
            return _say(f"akd: {e}")
        if r.get("ok"):
            break
        if r.get("why") != WAIT_WHY or waited >= deadline:
            return _say(f"akd refused: {r.get('why')}")
        sleep(0.25)
        waited += 0.25
    rec = dict(r.get("launch") or {})
    argv = rec.get("argv")
    if not (isinstance(argv, list) and argv and argv[0] == "claude" and all(isinstance(a, str) for a in argv)):
        return _say("the launch is not a claude command line")
    env = {k: environ[k] for k in KEEP if k in environ}
    for k, v in (rec.get("env") or {}).items():
        if isinstance(k, str) and DISPLAY.fullmatch(k) and isinstance(v, str):
            env[k] = v
    env["AGENTRYKIT_AKD_SOCK"] = str(sock)
    if rec.get("config_dir"):
        env["CLAUDE_CONFIG_DIR"] = str(rec["config_dir"])
    if rec.get("cwd"):
        try:
            chdir(rec["cwd"])
        except OSError as e:
            return _say(f"cannot enter {rec['cwd']}: {e.strerror}")
    execvpe("claude", argv, env)
    return 0
