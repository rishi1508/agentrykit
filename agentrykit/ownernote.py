"""The only way the kit itself writes into the owner's Slack.

An automatic note reaches the owner only when the owner has to do something, and then as at most two short sentences
in plain words that name what to do. Everything else (what waits, ticket numbers, paths, commands, the text of a
message) is for Home's main chat, which decides what the owner hears. `send` refuses any other text, so a new
sender cannot slip one through: it returns why, and the caller tells Home.

Slack is the outbox `_home/slack-outbox/` (one `owner_note` file each; docs/ADDONS.md). No such folder: nothing sent.
"""
from __future__ import annotations

import json
import re
import time

from agentrykit import util

MAX_CHARS = 240
MAX_SENTENCES = 2
_INNER = re.compile(r"\b[A-Z]+-\d+\b|#\d|(?:^|[\s(\"'])[~.]?/\S+/|`|\bak [a-z]|\bpane\b|%\d", re.M)


def problem(text: str) -> str:
    """Why `text` is not fit for the owner ("" = fine)."""
    if not text.strip():
        return "it is empty"
    if "\n" in text or len(text) > MAX_CHARS:
        return f"it is longer than one paragraph of {MAX_CHARS} characters"
    if len(re.findall(r"[.!?](?=\s|$)", text)) > MAX_SENTENCES:
        return f"it has more than {MAX_SENTENCES} sentences"
    if _INNER.search(text):
        return "it names a ticket, a path, a command or a pane"
    return ""


def send(kind: str, text: str, now: float | None = None) -> str:
    """Queue `text` for the owner's Slack. "" = queued, else why not (nothing was written)."""
    from agentrykit import projects as PJ
    why = problem(text)
    if why:
        return f"not fit for the owner: {why}"
    box = PJ.home_dir() / "slack-outbox"
    if not box.is_dir():
        return "no slack-outbox to tell the owner"
    stem = f"{kind}-{int(time.time() if now is None else now)}"
    f, n = box / f"{stem}.json", 1
    while f.exists():
        f, n = box / f"{stem}-{n}.json", n + 1
    util.atomic_write(f, json.dumps({"id": f.stem, "kind": "owner_note", "text": text}, ensure_ascii=False) + "\n",
                      mode=0o600)
    return ""
