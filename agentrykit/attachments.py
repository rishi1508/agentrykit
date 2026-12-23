"""Evidence on tickets: screenshots, recordings, logs and diffs a worker attaches for review.

    ak board attach T-3 shot-dark.png shot-light.png [--caption "390 px, dark + light"]
    ak board attach T-3 --diff ak-t3                 # a reference to the branch, not a copy

Files are copied into <state>/board/attachments/T-n/ and listed on the ticket as
`attachments: [{file, kind, caption, at, by}]` (a diff entry has `ref` = the branch and no file).
Limits: the types in KINDS, at most `limits.attachment_mb` MB each, MAX_PER_TICKET per ticket.
`ak board archive` moves the folder to archive/attachments/T-n/ with the ticket.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from agentrykit import board as B

KINDS = {
    ".png": "image", ".jpg": "image", ".jpeg": "image", ".webp": "image", ".gif": "image",
    ".mp4": "video", ".webm": "video",
    ".txt": "text", ".log": "text",
    ".patch": "diff",
}
MAX_PER_TICKET = 10
DEFAULT_MB = 20


def limit_mb(root: Path | None = None) -> int:
    try:
        return int(B.kit_config(root)["limits"].get("attachment_mb") or DEFAULT_MB)
    except Exception:  # no or broken config: the default limit still applies
        return DEFAULT_MB


def folder(board: B.Board, tid: str) -> Path:
    """Where a ticket's files live: the board's folder, or the archive's once the ticket is archived."""
    tid = B.norm_id(tid)
    live = board.dir / "attachments" / tid
    old = board.archive_dir / "attachments" / tid
    return old if not live.exists() and old.exists() else live


def kind_of(path: Path) -> str:
    k = KINDS.get(path.suffix.lower())
    if not k:
        raise B.BoardError(f"{path.name}: type not allowed (one of {', '.join(sorted(KINDS))})")
    return k


def _free_name(d: Path, name: str, taken: set[str]) -> str:
    stem, suf = os.path.splitext(name)
    n, out = 1, name
    while out in taken or (d / out).exists():
        n += 1
        out = f"{stem}-{n}{suf}"
    return out


def attach(board: B.Board, tid: str, files: list[str | Path], caption: str = "", by: str | None = None,
           max_mb: int | None = None) -> dict:
    """Copy `files` onto the ticket. All are checked first, so a bad one attaches nothing."""
    if not files:
        raise B.BoardError("nothing to attach: give files or --diff <branch>")
    max_mb = max_mb or limit_mb()
    paths = [Path(f) for f in files]
    kinds = []
    for p in paths:
        if not p.is_file():
            raise B.BoardError(f"{p}: no such file")
        kinds.append(kind_of(p))
        if p.stat().st_size > max_mb * 1024 * 1024:
            raise B.BoardError(f"{p.name}: over the {max_mb} MB limit (limits.attachment_mb)")
    by = by or B.me()
    with board.lock():
        t = board.get(tid)
        have = t.get("attachments") or []
        if len(have) + len(paths) > MAX_PER_TICKET:
            raise B.BoardError(f"{t['id']} has {len(have)} attachments; at most {MAX_PER_TICKET} per ticket")
        d = folder(board, t["id"])
        d.mkdir(parents=True, exist_ok=True)
        ts = B.now()
        taken: set[str] = set()
        added = []
        for p, k in zip(paths, kinds):
            name = _free_name(d, p.name, taken)
            taken.add(name)
            shutil.copyfile(p, d / name)
            added.append({"file": name, "kind": k, "caption": caption, "at": ts, "by": by})
        t["attachments"] = have + added
        t["notes"].append(B.make_note(ts, by, "attached " + ", ".join(a["file"] for a in added)))
        t["updated"] = ts
        board._write(t)
        return t


def attach_diff(board: B.Board, tid: str, branch: str, caption: str = "", by: str | None = None,
                root: Path | None = None) -> dict:
    """Record the ticket's branch as a diff reference (the web page diffs it against main on demand)."""
    root = root or B.project_root()
    ok = subprocess.run(["git", "rev-parse", "--verify", "--quiet", f"{branch}^{{commit}}"], cwd=root,
                        capture_output=True, text=True).returncode == 0
    if not ok:
        raise B.BoardError(f"no branch {branch!r} in {root}")
    by = by or B.me()
    with board.lock():
        t = board.get(tid)
        have = [a for a in t.get("attachments") or [] if not (a.get("kind") == "diff" and a.get("ref") == branch)]
        if len(have) >= MAX_PER_TICKET:
            raise B.BoardError(f"{t['id']} has {len(have)} attachments; at most {MAX_PER_TICKET} per ticket")
        ts = B.now()
        t["attachments"] = have + [{"file": "", "kind": "diff", "ref": branch, "caption": caption, "at": ts, "by": by}]
        t["branch"] = branch
        t["notes"].append(B.make_note(ts, by, f"attached diff of {branch}"))
        t["updated"] = ts
        board._write(t)
        return t


def archive_move(board: B.Board, tid: str) -> None:
    """Move a ticket's folder into the archive (called by Board.archive under its lock)."""
    src = board.dir / "attachments" / tid
    if src.is_dir():
        dst = board.archive_dir / "attachments" / tid
        dst.parent.mkdir(parents=True, exist_ok=True)
        os.replace(src, dst)


def render(board: B.Board, t: dict) -> list[str]:
    att = t.get("attachments") or []
    if not att:
        return []
    d = folder(board, t["id"])
    lines = ["", "ATTACHMENTS:"]
    for a in att:
        where = f"diff of branch {a['ref']}" if a.get("kind") == "diff" and a.get("ref") else str(d / a["file"])
        cap = f"  \"{a['caption']}\"" if a.get("caption") else ""
        lines.append(f"  [{a['kind']}] {where}{cap}  ({a['at'][:16]}, {a['by']})")
    return lines
