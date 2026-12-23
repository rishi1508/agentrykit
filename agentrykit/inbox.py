"""The inbox: things the owner jotted down that are not tickets yet, each routed to a ticket later.

One JSON object per line in `<state>/inbox.jsonl`:

    {"id": "I-3", "at": "2026-01-16T02:40:00+05:30", "by": "sam", "text": "dark mode on the web page", "to": ""}

`to` is the ticket it went to ("T-12"), "" while open. Rewritten whole under the board's lock on every change
(the file is small), so a reader never sees half a line.

A markdown inbox comes in with `ak import board … --inbox INBOX.md` (one item per line starting `- `, extra lines
indented under it, optionally `{I-n}` and `(11 Jan 06:21)` in front, `→ ACME-n T-m` marks anywhere: a project key or the old T-). Such an item
also keeps `imported: true`, `raw` (its exact lines), `marks` (every ticket it went to), `src_id` and `src_at`, so
`ak export board` writes the file back byte for byte. One with no `{I-n}` gets the next free id here.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

from agentrykit import board as B

ID_RE = re.compile(r"\{(I-\d+)\}\s*")
AT_RE = re.compile(r"\((\d{1,2} [A-Z][a-z]{2} \d\d:\d\d)\)\s*")
MARK_RE = re.compile(r"→\s*((?:[A-Z][A-Z0-9]{0,15}-\d+[\s,]*)+)")
_ONE_MARK = re.compile(r"[A-Z][A-Z0-9]{0,15}-\d+")


class InboxError(ValueError):
    pass


class Inbox:
    def __init__(self, board: "B.Board"):
        self.board = board
        self.path = Path(board.dir).parent / "inbox.jsonl"

    def all(self) -> list[dict]:
        if not self.path.is_file():
            return []
        out = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
        return out

    def open_items(self) -> list[dict]:
        return [i for i in self.all() if not i.get("to")]

    def _save(self, items: list[dict]) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text("".join(json.dumps(i, ensure_ascii=False) + "\n" for i in items), encoding="utf-8")
        os.replace(tmp, self.path)

    def add(self, text: str, by: str | None = None) -> dict:
        text = B.clean_text(text).strip()
        if not text:
            raise InboxError("an inbox item needs some text")
        with self.board.lock():
            items = self.all()
            item = {"id": f"I-{_next_n(items)}", "at": B.now(), "by": by or B.me(), "text": text, "to": ""}
            self._save(items + [item])
            return item

    def route(self, iid: str, tid: str, by: str | None = None) -> dict:
        """Mark the item as gone to ticket `tid` (which must exist), with a note on the ticket."""
        iid = iid.strip().upper()
        tid = B.norm_id(tid)
        t = self.board.get(tid)                    # raises when there is no such ticket
        with self.board.lock():
            items = self.all()
            item = next((i for i in items if i.get("id") == iid), None)
            if not item:
                raise InboxError(f"no inbox item {iid}")
            if item.get("to"):
                raise InboxError(f"{iid} already went to {B.shown(item['to'], self.board.key)}")
            item["to"] = t["id"]
            self._save(items)
        self.board.update(t["id"], note=f"from inbox {iid}: {item['text']}", by=by)
        return item


def _next_n(items: list[dict]) -> int:
    return max((int(i["id"][2:]) for i in items if str(i.get("id", "")).startswith("I-")
                and i["id"][2:].isdigit()), default=0) + 1


# ---------------------------------------------------------------- markdown import / export
def load(state: Path) -> list[dict]:
    return Inbox(B.Board(state)).all()


def marks_of(text: str) -> list[str]:
    return [m for g in MARK_RE.findall(text) for m in _ONE_MARK.findall(g)]


def marks(i: dict) -> list[str]:
    """Every ticket an item went to: its imported marks, then `to` when it was routed here."""
    out = list(i.get("marks") or [])
    if i.get("to") and i["to"] not in out:
        out.append(i["to"])
    return out


def parse_md(text: str) -> list[dict]:
    """Items of a markdown inbox, each with its exact lines in `raw`."""
    items: list[dict] = []
    cur: list[str] | None = None

    def close():
        if cur is not None:
            items.append(_item("\n".join(cur)))
    for line in text.splitlines():
        if line.startswith("- "):
            close()
            cur = [line]
        elif cur is not None and line[:1] in (" ", "\t") and line.strip():
            cur.append(line)
        else:
            close()
            cur = None
    close()
    return items


def _item(raw: str) -> dict:
    body = raw[2:]
    m = ID_RE.match(body)
    iid = m.group(1) if m else ""
    body = body[m.end():] if m else body
    m = AT_RE.match(body)
    at = m.group(1) if m else ""
    body = body[m.end():] if m else body
    ms = marks_of(raw)
    return {"src_id": iid, "src_at": at, "text": MARK_RE.sub("", body).rstrip(), "to": ms[0] if ms else "",
            "marks": ms, "raw": raw, "imported": True}


def _key(i: dict) -> str:
    return i.get("src_id") or MARK_RE.sub("", i.get("raw") or i["text"]).strip()


def digest(items: list[dict]) -> str:
    """The no-loss hash: each item's exact text and marks, in order."""
    return hashlib.sha256("\n".join(json.dumps([i.get("raw") or i["text"], marks(i)], ensure_ascii=False)
                                    for i in items).encode()).hexdigest()


def import_md(state: Path, src: Path, dry_run: bool = False, by: str = "import") -> dict:
    """Copy a markdown inbox in. Idempotent: an item already here (same {I-n}, or the same text) is updated in place
    (new marks), a new one is appended; items made in AgentryKit are left alone."""
    src = Path(src)
    raw_text = src.read_text()
    got = parse_md(raw_text)
    box = Inbox(B.Board(state))
    box.path.parent.mkdir(parents=True, exist_ok=True)
    with box.board.lock():
        have = box.all()
        idx = {_key(i): n for n, i in enumerate(have) if i.get("imported")}
        taken = [{"id": i["src_id"]} for i in got]          # a source id is never handed to another item
        s = {"items": len(got), "new": 0, "updated": 0, "unchanged": 0, "dry_run": dry_run}
        for i in got:
            n = idx.get(_key(i))
            if n is None:
                iid = i["src_id"] or f"I-{_next_n(have + taken)}"
                have.append({"id": iid, "at": "", "by": by} | i)
                s["new"] += 1
            elif have[n].get("raw") != i["raw"]:
                have[n] = have[n] | i
                s["updated"] += 1
            else:
                s["unchanged"] += 1
        if not dry_run:
            box._save(have)
            from agentrykit.importers import board_json as BJ
            meta = BJ.load_meta(state)
            lines = raw_text.splitlines()
            first = next((n for n, ln in enumerate(lines) if ln.startswith("- ")), len(lines))
            meta["inbox"] = {"path": str(src.resolve()), "sha256": BJ.sha(raw_text.encode()),
                             "head": "\n".join(lines[:first]), "newline": raw_text.endswith("\n")}
            BJ._save_meta(state, meta)
    return s


def render_import(s: dict) -> str:
    return (("DRY RUN (nothing written): " if s["dry_run"] else "") +
            f"inbox: {s['items']} items ({s['new']} new, {s['updated']} updated, {s['unchanged']} unchanged)")


def line_of(i: dict, key: str | None = None) -> str:
    """An item as one markdown entry (its exact lines when it came from markdown and its marks did not change).
    A mark it got here (routed to T-12) is written with the project key: → ACME-12."""
    ms = marks(i)
    if i.get("raw") and marks_of(i["raw"]) == ms:
        return i["raw"]
    had = set(marks_of(i.get("raw") or ""))
    ms = [m if m in had else B.shown(m, key) for m in ms]
    if i.get("raw"):
        base = MARK_RE.sub("", i["raw"]).rstrip()
    else:
        base = "- " + (f"{{{i['id']}}} " if i.get("id") else "") + i["text"].replace("\n", "\n  ")
    return base + (" → " + " ".join(ms) if ms else "")


def export_md(state: Path) -> str:
    from agentrykit.importers import board_json as BJ
    meta = BJ.load_meta(state).get("inbox") or {}
    head = meta.get("head", "")
    box = Inbox(B.Board(state))
    body = "\n".join(line_of(i, box.board.key) for i in box.all())
    return (head + "\n" if head else "") + body + ("\n" if meta.get("newline", True) else "")
