"""Is a Claude account signed in? Asked before a team starts (`ak up`) and by `ak doctor`, so a signed-out
account is one plain line here and not a row of chats that die at start.

`claude auth status --json` answers; an older Claude Code without it gives "unknown", which never blocks.
"""
from __future__ import annotations

import json
import os

from . import util


def status(config_dir: str = "", run=None) -> tuple[str, str]:
    """-> ('in' | 'out' | 'unknown', one line). `config_dir` '' = the current login. Shows no account name."""
    run = run or util.run
    env = {"CLAUDE_CONFIG_DIR": os.path.expanduser(config_dir)} if config_dir else None
    r = run(["claude", "auth", "status", "--json"], timeout=30, env=env)
    try:
        data = json.loads(r.stdout or "")
        signed = data["loggedIn"]
    except (ValueError, KeyError, TypeError):
        return "unknown", "could not tell (`claude auth status` gave no answer)"
    if signed:
        return "in", "signed in" + (f" ({data['subscriptionType']})" if data.get("subscriptionType") else "")
    return "out", "not signed in"


def how(config_dir: str = "") -> str:
    """What to type to sign in."""
    return (f"CLAUDE_CONFIG_DIR={config_dir} claude" if config_dir else "claude") + "   then type /login"
