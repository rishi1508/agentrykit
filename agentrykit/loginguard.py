"""A Claude login that runs out is said once, and once more when it is back. Run by the machine ticker.

Every chat on a login that ran out answers each message with "Please run /login" and stands still, for hours if it
happens at night, and none of them can tell the owner. The kit cannot sign in either: it says so and nothing more.

- **Out:** the newest reply of any live chat on that login is Claude Code's sign-in error, at two looks in a row.
- **Back:** a chat on it answers again.
- Read from the chats' own transcripts (`<login>/sessions/<pid>.json` names each live chat, `<login>/projects/` holds
  what it said). No login file is opened and nothing is signed in.
- Out: the owner is asked on Slack to sign in, in two plain sentences, and Home's main chat hears the whole story.
  Back: Home only, there is nothing left for the owner to do.
- While no login a project may use answers, and for an hour after, its "work is stuck" and "silent" lines are not
  sent (`quiet`): they would only repeat it.

State: `_home/logins-out.json`.
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import re
import time
from pathlib import Path

from agentrykit import util

TAIL = 256 * 1024             # this much of a transcript's end is read
FRESH_SEC = 24 * 3600         # an older error in a chat nobody uses is not news
GRACE_SEC = 3600              # after the login is back, the teams get this long to pick up before "stuck" is said
_NOT_SIGN_IN = re.compile(r"disabled (?:Claude )?subscription access|\b403\b", re.I)   # signed in, but not allowed


def _x(d) -> str:
    return os.path.normpath(os.path.expanduser(str(d)))


def _state_file() -> Path:
    from agentrykit import projects as PJ
    return PJ.home_dir() / "logins-out.json"


def _load() -> dict:
    try:
        st = json.loads(_state_file().read_text())
    except (OSError, ValueError):
        st = {}
    return st if isinstance(st, dict) else {}


# ---------------------------------------------------------------- what the chats say

def _at(iso) -> float:
    try:
        return _dt.datetime.fromisoformat(str(iso).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def last_reply(transcript: Path, since: float = 0.0) -> tuple[float, bool] | None:
    """(when, it was the sign-in error) of the chat's newest reply after `since`; None = no such reply."""
    try:
        with open(transcript, "rb") as fh:
            fh.seek(max(0, os.fstat(fh.fileno()).st_size - TAIL))
            lines = fh.read().splitlines()
    except OSError:
        return None
    for raw in reversed(lines):
        if b'"assistant"' not in raw:
            continue
        try:
            d = json.loads(raw)
        except ValueError:
            continue              # the cut first line, or one half written
        if not isinstance(d, dict) or d.get("type") != "assistant":
            continue
        at = _at(d.get("timestamp"))
        if at < since:
            return None
        text = json.dumps((d.get("message") or {}).get("content"), ensure_ascii=False)
        if not d.get("isApiErrorMessage"):
            if (d.get("message") or {}).get("model") == "<synthetic>":
                continue          # Claude Code's own line, not an answer
            return at, False
        if d.get("error") == "authentication_failed" and "/login" in text and not _NOT_SIGN_IN.search(text):
            return at, True
        # another error (overloaded, a limit) says nothing about the sign-in: look further back
    return None


def replies(dirs: list[Path] | None = None, alive=None) -> dict[str, list[tuple[str, float, bool]]]:
    """login dir -> [(chat's name, when it last replied, that was the sign-in error)] of the live chats."""
    from agentrykit import ccsock as CS
    alive = alive or CS._alive
    out: dict[str, list[tuple[str, float, bool]]] = {}
    for sdir in CS.sessions_dirs() if dirs is None else dirs:
        for f in sorted(sdir.glob("*.json")) if sdir.is_dir() else []:
            try:
                d = json.loads(f.read_text())
            except (OSError, ValueError):
                continue
            sid = d.get("sessionId") if isinstance(d, dict) else None
            if not sid or not isinstance(d.get("pid"), int) or not alive(d["pid"]):
                continue
            slug = re.sub(r"[^A-Za-z0-9]", "-", str(d.get("cwd", "")))
            t = sdir.parent / "projects" / slug / f"{sid}.jsonl"
            if not t.is_file():
                t = next(iter((sdir.parent / "projects").glob(f"*/{sid}.jsonl")), t)
            # only what it said since this process started: a resumed chat brings its old replies along
            r = last_reply(t, float(d.get("startedAt") or 0) / 1000)
            if r:
                out.setdefault(_x(sdir.parent), []).append((str(d.get("name") or sid[:8]), *r))
    return out


# ---------------------------------------------------------------- saying it

def _short(d: str) -> str:
    return re.sub(rf"^{re.escape(str(Path.home()))}(?=/|$)", "~", d)


def _names(names: list[str]) -> str:
    names = sorted(set(names))
    return ", ".join(names[:8]) + (f" and {len(names) - 8} more" if len(names) > 8 else "")


def _tell(text: str, owner: str = "") -> None:
    from agentrykit import home as H
    from agentrykit import ownernote as ON
    if owner:
        ON.send("login", owner)
    H.say(text, "ak")


def check(now: float | None = None, *, seen=None, tell=None, state: dict | None = None) -> list[str]:
    """One look. Returns what it did, for the tick log."""
    now = time.time() if now is None else now
    seen, tell = replies() if seen is None else seen, tell or _tell
    st = _load() if state is None else state
    before = json.dumps(st, sort_keys=True)
    did: list[str] = []
    for d, rows in seen.items():
        bad = [r for r in rows if r[2]]
        good = max((r[1] for r in rows if not r[2]), default=0.0)
        newest = max((r[1] for r in bad), default=0.0)
        e = st.get(d) or {}
        if newest > good and (e.get("out") or now - newest < FRESH_SEC):
            if e.get("out"):
                continue
            if not e.get("suspect"):          # one look may catch a chat in the middle of a sign-in
                st[d] = {**e, "suspect": True}
                continue
            since = min(r[1] for r in bad if r[1] > good)
            st[d] = {"out": since}
            tell(f"The Claude login in {_short(d)} ran out at {_dt.datetime.fromtimestamp(since):%H:%M}. The chats on it "
                 f"stand still until you sign in: type /login in one of them ({_names([r[0] for r in bad])}). "
                 "I'll say once when it is back.",
                 f"A Claude sign-in ran out at {_dt.datetime.fromtimestamp(since):%H:%M}, and the chats on it stand "
                 "still. Please type /login in one of them at the computer.")
            did.append(f"login {_short(d)} ran out: told the owner")
        elif e.get("out") and good > newest:
            mins = max(1, round((good - e["out"]) / 60))
            still = _names([r[0] for r in bad])
            st[d] = {"back": now}
            tell(f"The Claude login in {_short(d)} is back, after {mins // 60} h {mins % 60:02d} min."
                 + (f" Not heard from since: {still}; a message wakes each of them." if still else ""))
            did.append(f"login {_short(d)} is back: told the main chat")
        elif e.get("suspect"):
            st[d] = {k: v for k, v in e.items() if k != "suspect"}
    if state is None and json.dumps(st, sort_keys=True) != before:
        util.atomic_write(_state_file(), json.dumps(st, indent=1, sort_keys=True) + "\n")
    return did


def quiet(cfg: dict, now: float | None = None, state: dict | None = None) -> bool:
    """No login this project may use answers (or the last one is only just back): a "stuck" line adds nothing."""
    from agentrykit import logins
    now = time.time() if now is None else now
    st = _load() if state is None else state
    held = {d for d, e in st.items() if isinstance(e, dict)
            and (e.get("out") or 0 <= now - float(e.get("back") or 0) < GRACE_SEC)}
    if not held:
        return False
    mine = {_x(d) for d in logins.get().dirs(cfg)}
    return bool(mine & held) and not mine - held - {_x(d) for d in logins.get().unusable(cfg)}


def tick(now: float | None = None) -> list[str]:
    """The ticker's call. Never raises."""
    try:
        return check(now)
    except Exception as e:  # noqa: BLE001 - said in the tick log
        return [f"login check failed: {type(e).__name__}: {e}"]
