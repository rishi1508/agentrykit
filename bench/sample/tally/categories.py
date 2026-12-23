"""User-defined category aliases, e.g. 'groceries' -> 'food'."""
from __future__ import annotations

import json
import os
from pathlib import Path


def load_aliases(home: Path) -> dict[str, str]:
    p = home / "aliases.json"
    if not p.exists():
        return {}
    with open(p) as f:
        return json.load(f)


def save_aliases(home: Path, aliases: dict[str, str]) -> None:
    home.mkdir(parents=True, exist_ok=True)
    p = home / "aliases.json"
    tmp = p.with_suffix(".tmp")
    with open(tmp, "w") as f:
        json.dump(aliases, f, indent=1, sort_keys=True)
    os.replace(tmp, p)


def set_alias(home: Path, alias: str, target: str) -> None:
    aliases = load_aliases(home)
    aliases[alias.strip().lower()] = target.strip().lower()
    save_aliases(home, aliases)


def resolve(aliases: dict[str, str], category: str) -> str:
    c = category.strip().lower()
    seen = set()
    while c in aliases and c not in seen:
        seen.add(c)
        c = aliases[c]
    return c
