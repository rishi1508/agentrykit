from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path

from tally.models import Entry


def _path(home: Path) -> Path:
    return home / "entries.json"


def load_entries(home: Path) -> list[Entry]:
    p = _path(home)
    if not p.exists():
        return []
    with open(p) as f:
        data = json.load(f)
    return [Entry.from_dict(d) for d in data.get("entries", [])]


def save_entries(home: Path, entries: list[Entry]) -> None:
    home.mkdir(parents=True, exist_ok=True)
    p = _path(home)
    tmp = p.with_suffix(".tmp")
    with open(tmp, "w") as f:
        json.dump({"entries": [e.to_dict() for e in entries]}, f, indent=1)
    os.replace(tmp, p)


def add_entry(home: Path, day: dt.date, amount: int, category: str, note: str = "",
              tags: list[str] | None = None) -> Entry:
    entries = load_entries(home)
    next_id = max((e.id for e in entries), default=0) + 1
    e = Entry(next_id, day, amount, category.strip().lower(), note, list(tags or []))
    entries.append(e)
    save_entries(home, entries)
    return e


def remove_entry(home: Path, entry_id: int) -> bool:
    entries = load_entries(home)
    kept = [e for e in entries if e.id != entry_id]
    if len(kept) == len(entries):
        return False
    save_entries(home, kept)
    return True


def between(entries: list[Entry], start: dt.date, end: dt.date) -> list[Entry]:
    """Entries with start <= day <= end (both ends inclusive), oldest first."""
    return sorted((e for e in entries if start <= e.day < end), key=lambda e: (e.day, e.id))
