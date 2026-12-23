"""Which safety tier this machine runs, and whose uid is the owner's.

- **strict**: chats run as a second Unix user, `ak-agent` (gates as `ak-gate`). The owner's verbs decide by
  `os.getuid() == owner_uid()`; no environment variable or process ancestor is read for that decision.
- **contained** and **guard only**: chats run as the owner; agentrykit/owner.py falls back to reading the
  chat's environment and the processes above it.

The tier and the owner's uid are kept in the owner's own state, `_owner/safety.json` (`ak strict on` writes
it), never in a repo. Two checks keep a same-user chat from writing that file to switch the env checks off:
the file counts only when it belongs to the uid it names, and strict counts only when the agent user really
exists (making a user needs root). A process that runs as `ak-agent` or `ak-gate` is in strict mode whatever
its own HOME holds, so it can never pass as the owner.
"""
from __future__ import annotations

import json
import os
import pwd
from pathlib import Path

from . import ownerstate

STRICT, CONTAINED, GUARD_ONLY = "strict", "contained", "guard only"
TIERS = (STRICT, CONTAINED, GUARD_ONLY)
AGENT_USER, GATE_USER = "ak-agent", "ak-gate"
FILE = "safety.json"


def safety_file() -> Path:
    return ownerstate.owner_dir() / FILE


def _user(uid: int) -> str | None:
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return None


def _exists(name: str) -> bool:
    try:
        pwd.getpwnam(name)
        return True
    except KeyError:
        return False


def _record() -> dict:
    """The owner's record, or {} when there is none or it is not the owner's own (wrong file owner, a
    group/world-writable file, a uid that does not match the file)."""
    f = safety_file()
    try:
        st = f.stat()
        data = json.loads(f.read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or st.st_mode & 0o022:
        return {}
    uid = data.get("owner_uid")
    if not isinstance(uid, int) or isinstance(uid, bool) or st.st_uid != uid:
        return {}
    return data


def is_agent_user(uid: int | None = None) -> bool:
    """Does this process run as the kit's agent or gate user?"""
    return _user(os.getuid() if uid is None else uid) in (AGENT_USER, GATE_USER)


def tier() -> str:
    """strict, contained or guard only (the default: nothing set up)."""
    if is_agent_user():
        return STRICT
    rec = _record()
    t = rec.get("tier")
    if t == STRICT and not _exists(AGENT_USER):
        return GUARD_ONLY                 # a record without the user behind it is not a boundary
    return t if t in TIERS else GUARD_ONLY


def owner_uid() -> int | None:
    """The owner's uid in strict mode; None in the other tiers, or when this process cannot read the record
    (it runs as the agent user)."""
    if tier() != STRICT:
        return None
    uid = _record().get("owner_uid")
    return uid if isinstance(uid, int) and not is_agent_user(uid) else None


def is_owner() -> bool | None:
    """In strict mode: does this process run as the owner? None outside strict mode (ask the env checks)."""
    if tier() != STRICT:
        return None
    uid = owner_uid()
    return uid is not None and os.getuid() == uid


def record(t: str, uid: int | None = None) -> Path:
    """Write the owner's record (for `ak strict on|off`). The caller checked that the owner runs it."""
    if t not in TIERS:
        raise ValueError(f"tier must be one of {', '.join(TIERS)}")
    uid = os.getuid() if uid is None else uid
    ownerstate._write(safety_file(), json.dumps({"tier": t, "owner_uid": uid}, indent=1) + "\n")
    return safety_file()
