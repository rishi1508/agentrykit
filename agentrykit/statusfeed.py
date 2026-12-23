"""A kit chat's status line. Claude Code passes the status-line command a JSON payload on every refresh, with
`rate_limits` {five_hour, seven_day: {used_percentage, resets_at}} for the chat's own login. This stores them in the
machine's usage cache (agentrykit/statustab.py, keyed by the chat's CLAUDE_CONFIG_DIR) at most every FEED_SEC, so
the usage bars and the pacer never wait on the /usage panel, which Claude can rate-limit for up to an hour.
Then it runs the owner's own status line from that config dir's settings.json, if one is set, and prints what it prints. Never fails the status line: any error prints nothing more.
Run as `python3 -I statusfeed.py` (guard.statusfeed_command): the kit is put on the path from this file's place.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time

FEED_SEC = 30


def account() -> str:
    return os.path.normpath(os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude"))


def reading(payload: dict) -> dict | None:
    """The payload's rate_limits -> a usage-cache reading {five, five_reset, week, week_reset}; None without them."""
    rl = payload.get("rate_limits")
    if not isinstance(rl, dict):
        return None
    out = {}
    for name, key in (("five_hour", "five"), ("seven_day", "week")):
        w = rl.get(name)
        if isinstance(w, dict) and isinstance(w.get("used_percentage"), (int, float)):
            out[key] = round(float(w["used_percentage"]))
            if isinstance(w.get("resets_at"), (int, float)):
                out[key + "_reset"] = float(w["resets_at"])
    return out if "five" in out or "week" in out else None


def feed(payload: dict, now: float | None = None, path=None) -> bool:
    """Store the reading when it changed or the cached one is FEED_SEC old. True when stored."""
    from agentrykit import statustab as S
    r = reading(payload)
    if r is None:
        return False
    now = time.time() if now is None else now
    acct = account()
    row = S.read_cache(path).get(acct) or {}
    same = all(row.get(k) == v for k, v in r.items())
    if same and now - float(row.get("at") or 0) < FEED_SEC:
        return False
    S.store(acct, {**r, "source": "status line"}, path=path, now=now)
    return True


def own_status_line(raw: str) -> str:
    """What the owner's own statusLine command (this account's settings.json) prints for this payload; "" if none."""
    try:
        with open(os.path.join(account(), "settings.json")) as fh:
            cmd = ((json.load(fh) or {}).get("statusLine") or {}).get("command")
    except (OSError, ValueError, AttributeError):
        return ""
    if not isinstance(cmd, str) or not cmd.strip():
        return ""
    try:
        return subprocess.run(cmd, shell=True, input=raw, capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def main() -> int:
    raw = sys.stdin.read()
    try:
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
        feed(json.loads(raw))
    except Exception:  # noqa: BLE001 - a status line never fails the chat
        pass
    sys.stdout.write(own_status_line(raw))
    return 0


if __name__ == "__main__":
    sys.exit(main())
