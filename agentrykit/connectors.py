"""Which claude.ai connectors (Slack, Gmail, Calendar, Drive, ...) each running chat loaded.

Claude Code records the tools a chat gets in its transcript (`deferred_tools_delta` attachments); a connector's
tools are named `mcp__claude_ai_<Connector>__<tool>`. A connector that offers only `authenticate` is not signed
in on that account and is not counted. `ak doctor` and the cockpit's Status tab show the result.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

TOOL = re.compile(r"^mcp__claude_ai_(\w+?)__(\w+)$")
AUTH_ONLY = {"authenticate", "complete_authentication"}


_SCAN: dict[str, list] = {}   # path -> [byte offset, tools, seen]: a live statustab reads only what was added


def loaded(transcript: Path) -> list[str] | None:
    """Connector names the chat got, sorted; None when the transcript has no tool record yet."""
    key = str(transcript)
    try:
        with open(transcript, "rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            pos, tools, seen = _SCAN.get(key) or [0, set(), False]
            if size < pos:   # rewritten or truncated: start over
                pos, tools, seen = 0, set(), False
            fh.seek(pos)
            for raw in fh:                  # a line at a time: a long chat's transcript is hundreds of MB
                if not raw.endswith(b"\n"):   # half-written: read next time
                    break
                pos += len(raw)
                if b'"deferred_tools_delta"' not in raw:
                    continue
                try:
                    att = json.loads(raw.decode("utf-8", errors="replace")).get("attachment") or {}
                except ValueError:
                    continue
                if att.get("type") != "deferred_tools_delta":
                    continue
                seen = True
                for k in ("addedNames", "readdedNames", "surfacedNames"):
                    tools |= set(att.get(k) or [])
                tools -= set(att.get("removedNames") or [])
    except OSError:
        return None
    _SCAN[key] = [pos, tools, seen]
    if not seen:
        return None
    by: dict[str, set[str]] = {}
    for t in tools:
        m = TOOL.match(t)
        if m:
            by.setdefault(m.group(1), set()).add(m.group(2))
    return sorted(n.replace("_", " ") for n, ts in by.items() if ts - AUTH_ONLY)


def transcript(state: Path, account: str, role: str, ticket: str = "") -> Path | None:
    """The chat's transcript on `account`: its session id (agentrykit.share) under any project folder."""
    from agentrykit import share
    f = share.chat_file(state, f"{role}:{ticket}" if ticket else role)
    if not account or not f.is_file():
        return None
    sid = f.read_text().strip()
    key = (str(account), sid)
    hit = _FOUND.get(key)
    if hit is not None and hit.is_file():
        return hit
    hits = sorted(Path(account).expanduser().glob(f"projects/*/{sid}.jsonl"), key=lambda p: p.stat().st_mtime)
    if hits:
        _FOUND[key] = hits[-1]
    return hits[-1] if hits else None


_FOUND: dict[tuple[str, str], Path] = {}   # (account, session id) -> its transcript; a glob per frame cost ~0.8 s


def running(cfg: dict) -> list[dict]:
    """{role, ticket, account} of every chat in the project's cockpit (a top chat is known by `ak launch <role>`)."""
    from agentrykit import launch as L
    if not L.has_session(cfg):
        return []
    from agentrykit import logins
    fmt = L.SEP.join(["#{" + L.OPT_ROLE + "}", "#{" + L.OPT_TICKET + "}", "#{" + L.OPT_ACCOUNT + "}",
                      "#{pane_start_command}"])
    out = []
    for line in L.tmux("list-panes", "-s", "-t", f"={L.session_name(cfg)}", "-F", fmt, check=False).splitlines():
        role, ticket, acc, cmd = (line.split(L.SEP) + ["", "", "", ""])[:4]
        m = re.search(r"agentrykit launch (\S+)", cmd)
        if not (role or m):
            continue
        role = role or m.group(1)
        out.append({"role": role, "ticket": ticket, "account": acc or logins.get().role_login(cfg, role)})
    return out


def report(cfg: dict, state: Path) -> list[tuple[str, list[str] | None]]:
    """(chat label, connectors it loaded or None when not known yet) for every running chat."""
    from agentrykit import launch as L
    rows = []
    for c in running(cfg):
        label = c["role"].capitalize() + (f" · {c['ticket']}" if c["ticket"] else "")
        if not L.connectors_on(cfg, c["role"]):
            rows.append((label, []))
            continue
        t = transcript(state, c["account"], c["role"], c["ticket"])
        rows.append((label, loaded(t) if t else None))
    return rows


def describe(found: list[str] | None) -> str:
    if found is None:
        return "not known yet (no tool record in its transcript)"
    return ", ".join(found) if found else "none"
