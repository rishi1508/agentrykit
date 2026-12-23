"""The Claude login agent chats run on: the config dir named in `claude.config_dir`.

Every chat the kit starts (the top chat, a role's own chat, a worker, Home's main chat) runs with CLAUDE_CONFIG_DIR
set to it. There is no fallback: with none set the start is refused, never run on ~/.claude by default or with
CLAUDE_CONFIG_DIR unset, so no chat spends a plan nobody offered. `ak setup` asks once and writes it.
"""
from __future__ import annotations

import os


class NoAccount(Exception):
    pass


HOW = "name the Claude config dir your agents may use: `ak setup`, or in the project `ak config set claude.config_dir ~/.claude`"


def norm(d: str) -> str:
    """One spelling per dir: ~ expanded, no trailing slash."""
    return os.path.normpath(os.path.expanduser(str(d))) if d else ""


def configured(cfg: dict) -> list[str]:
    """What the config names, as written ([] = nothing yet)."""
    from agentrykit import logins
    return logins.get().configured(cfg)


def allowed_dirs(cfg: dict) -> list[str]:
    """What agent chats may use, as written."""
    from agentrykit import logins
    return logins.get().dirs(cfg)


def is_allowed(cfg: dict, d: str) -> bool:
    return bool(d) and norm(d) in {norm(x) for x in allowed_dirs(cfg)}


def resolve(cfg: dict, account: str = "", env: dict[str, str] | None = None) -> str:
    """The config dir (expanded) a chat runs on; `account` = the one the caller asks for. Raises NoAccount, never ""."""
    from agentrykit import logins
    return logins.get().resolve(cfg, account, os.environ if env is None else env)
