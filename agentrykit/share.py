"""The chats the kit resumes: one Claude chat per role, one per ticket.

A chat is the file `<config dir>/projects/<cwd as a folder name>/<session id>.jsonl`.

- The kit picks the session id itself (`--session-id` on the first start) and keeps it in
  `<state>/chats/<role>[-<ticket>]`: a solo role (lead, assistant) has one chat for good; a worker has
  one per ticket, so a requeued ticket resumes its old chat (`--resume <session id>`).
- A chat given up for a new id (`new_chat`) is kept in `<chat file>.old`, and its successor's first message
  names the old transcript.
- A chat is never opened twice: a live claude process that has the id open (`<config dir>/sessions/*.json`)
  stops the launch.

`launch.resume_chats = false` turns all of it off.
"""
from __future__ import annotations

import json
import os
import re
import time
import uuid
from pathlib import Path

from agentrykit import procfs


class ShareError(Exception):
    pass


def project_dir(cwd) -> str:
    """Claude's folder name for a working directory: every character that is not a letter or digit -> '-'."""
    return re.sub(r"[^A-Za-z0-9]", "-", os.path.realpath(cwd))


def transcript(account: Path, cwd, sid: str) -> Path:
    return Path(account) / "projects" / project_dir(cwd) / f"{sid}.jsonl"


def chat_file(state: Path, key: str) -> Path:
    return Path(state) / "chats" / re.sub(r"[^A-Za-z0-9._-]", "-", key)


def chat_id(state: Path, key: str) -> str:
    """The session id for `key` (a role, or `role:ticket`), made on first use. One file per key, created
    exclusively, so chats starting at the same moment never lose each other's id."""
    f = chat_file(state, key)
    f.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(f, "x") as fh:
            fh.write(str(uuid.uuid4()) + "\n")
    except FileExistsError:
        pass
    return f.read_text().strip()


def _is_claude(pid: int) -> bool:
    """Is this live pid a claude process? (A finished chat's pid can be reused.) Unknown = yes."""
    try:
        cmd = procfs.read(pid, "cmdline")
    except OSError:
        return True
    return b"claude" in cmd


def open_elsewhere(dirs: list[Path], sid: str, is_claude=None) -> tuple[int, Path] | None:
    """(pid, config dir) of a live claude process that has this chat open."""
    is_claude = is_claude or _is_claude
    for a in dict.fromkeys(Path(a) for a in dirs):
        for f in sorted((a / "sessions").glob("*.json")):
            try:
                d = json.loads(f.read_text())
                if d.get("sessionId") != sid:
                    continue
                pid = int(d["pid"])
                os.kill(pid, 0)
            except PermissionError:
                pass                                   # alive, another user's
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                continue
            if is_claude(pid):
                return pid, a
    return None


def _chat_dirs(state: Path, cfg: dict, role: str, ticket: str, env: dict[str, str]):
    from agentrykit import logins
    sid = chat_id(state, f"{role}:{ticket}" if ticket else role)
    home = Path(env.get("HOME") or Path.home())
    target = Path(env.get("CLAUDE_CONFIG_DIR") or home / ".claude")
    return sid, logins.get().chat_dirs(cfg, home) + [target], target


def live_chat(state: Path, cfg: dict, role: str, ticket: str = "", env: dict[str, str] | None = None):
    """(pid, config dir) of the live claude process that has the role's (or ticket's) own chat open, else None."""
    sid, dirs, _ = _chat_dirs(state, cfg, role, ticket, dict(os.environ if env is None else env))
    return open_elsewhere(dirs, sid)


def transcript_of(state: Path, cfg: dict, role: str, cwd, env: dict[str, str] | None = None) -> Path | None:
    """The newest transcript of the role's own chat; None: it has no chat yet."""
    if not chat_file(state, role).is_file():
        return None
    sid, dirs, _ = _chat_dirs(state, cfg, role, "", dict(os.environ if env is None else env))
    files = [f for f in (transcript(a, cwd, sid) for a in dict.fromkeys(dirs)) if f.is_file()]
    return max(files, key=lambda f: f.stat().st_mtime, default=None)


def new_chat(state: Path, key: str, sid: str = "") -> str:
    """Give `key` a new session id (`sid`, else a fresh one); the old one is appended to `<chat file>.old`."""
    f = chat_file(state, key)
    old = f.read_text().strip() if f.is_file() else ""
    if old:
        with open(f.with_name(f.name + ".old"), "a") as fh:
            fh.write(old + "\n")
    tmp = f.with_name(f.name + ".tmp")
    tmp.write_text((sid or str(uuid.uuid4())) + "\n")
    os.replace(tmp, f)
    return f.read_text().strip()


def retired(state: Path, key: str, dirs: list[Path], cwd) -> str:
    """The newest transcript of the chat this key had before its last new id ("" = none)."""
    try:
        old = chat_file(state, key).with_name(chat_file(state, key).name + ".old").read_text().split()
    except OSError:
        return ""
    files = [f for f in (transcript(a, cwd, old[-1]) for a in dict.fromkeys(dirs)) if f.is_file()] if old else []
    return str(max(files, key=lambda f: f.stat().st_mtime)) if files else ""


def find_chat(state: Path, key: str, sid: str, dirs: list[Path], target: Path, cwd) -> tuple[str, bool, str]:
    """(session id, whether it is there to resume, the older transcript a fresh chat should be told of)."""
    if transcript(target, cwd, sid).is_file():
        return sid, True, ""
    return sid, False, retired(state, key, dirs, cwd)


COLD_SEC = 3600             # the prompt cache of a chat ends after an hour: woken later, it pays for its whole context
COLD_TOKENS = 60_000        # a smaller chat costs no more than a fresh start


def stood_long(state: Path, ticket: str, f: Path, now: float | None = None) -> bool:
    """This worker chat is cold and big, and it left a handover or checkpoint when it stopped: a fresh chat goes
    on from that note for less. Without such a note it is resumed."""
    from agentrykit import asks, board
    try:
        last = next((o for o in reversed(asks._records(f, 1 << 20)) if o.get("type") == "assistant"
                     and not o.get("isApiErrorMessage") and (o.get("message") or {}).get("usage")), None)
        if not last:
            return False
        at, u = asks._time(last["timestamp"]), last["message"]["usage"]
        size = sum(int(u.get(k) or 0) for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
        if size < COLD_TOKENS or (now or time.time()) - at.timestamp() < COLD_SEC:
            return False
        for n in reversed(board.Board(state).get(ticket).get("notes") or []):
            if str(n.get("text", "")).lower().startswith(("handover", "checkpoint", "requeued: handover")):
                return board.parse_time(n["at"]).timestamp() > at.timestamp() - 1800
    except Exception:  # noqa: BLE001 - unsure: resume it, as always
        pass
    return False


def session_args(state: Path, cfg: dict, role: str, ticket: str, cwd, env: dict[str, str],
                 moved: list | None = None) -> list[str]:
    """`--resume <id>` when the role's (or ticket's) chat exists, else `--session-id <id>`. The older transcript a
    fresh chat takes over from is appended to `moved`, for the caller's first message."""
    from agentrykit import logins
    if not cfg.get("launch", {}).get("resume_chats", True):
        return []
    sid, dirs, target = _chat_dirs(state, cfg, role, ticket, env)
    live = open_elsewhere(dirs, sid)
    if live:
        raise ShareError(f"this chat ({sid}) is already open in process {live[0]} on {live[1]}; close it first")
    key = f"{role}:{ticket}" if ticket else role
    sid, there, old = logins.get().find_chat(state, key, sid, dirs, target, cwd)
    why = ""
    if there and ticket:
        from agentrykit import fullchat
        if fullchat.gave_up(transcript(target, cwd, sid), typed=True):   # resumed, it would end there again
            sid, there, old = logins.get().find_chat(state, key, new_chat(state, key), dirs, target, cwd)
        elif stood_long(state, ticket, transcript(target, cwd, sid)):
            sid, there, old = logins.get().find_chat(state, key, new_chat(state, key), dirs, target, cwd)
            why = "stood for over an hour after its handover"
    if old and moved is not None:
        moved += [old, why] if why else [old]
    return ["--resume" if there else "--session-id", sid]


_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def parse_chats(text: str) -> list[tuple[str, str]]:
    """'role session-id' lines ('#' comments and blank lines skipped) -> [(role, id)]."""
    out = []
    for n, line in enumerate(text.splitlines(), 1):
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) != 2 or not _UUID.match(parts[1].lower()):
            raise ValueError(f"line {n}: want 'role session-id', got {line!r}")
        out.append((parts[0], parts[1].lower()))
    return out


def import_chats(state: Path, dirs: list[Path], cwd, text: str, *, mapping: dict | None = None,
                 force: bool = False, dry_run: bool = False, is_claude=None) -> dict:
    """Adopt another setup's solo chats: each `role id` becomes the role's chat (<state>/chats/<role>),
    so the role's next start resumes THAT chat. An id the kit already holds for a different chat is a conflict
    (kept) unless `force`. A chat whose transcript is not there is rejected: resuming it would start a new, empty
    chat."""
    from agentrykit import logins
    mapping = mapping or {}
    dirs = list(dict.fromkeys(Path(a) for a in dirs))
    rep = {"chats": [], "rejected": [], "conflicts": [], "dry_run": dry_run}
    for old, sid in parse_chats(text):
        role = mapping.get(old, old)
        row = {"role": role, "from": old, "id": sid}
        rep["chats"].append(row)
        f = chat_file(state, role)
        have = f.read_text().strip() if f.is_file() else ""
        if not any(transcript(a, cwd, sid).is_file() for a in dirs):
            row["result"] = "rejected: no transcript found"
            rep["rejected"].append(role)
            continue
        if have and have != sid and not force:
            row["result"] = f"conflict: the kit already holds {have}"
            rep["conflicts"].append(role)
            continue
        row["result"] = "unchanged" if have == sid else ("replaced " + have if have else "added")
        if not dry_run and have != sid:
            f.parent.mkdir(parents=True, exist_ok=True)
            tmp = f.with_name(f.name + ".tmp")
            tmp.write_text(sid + "\n")
            os.replace(tmp, f)
        row.update(logins.get().link_imported(dirs, cwd, sid, open_elsewhere(dirs, sid, is_claude), dry_run))
    return rep


def format_import(rep: dict) -> str:
    lines = ["chats import" + (" (dry run, nothing written)" if rep.get("dry_run") else "")]
    for r in rep["chats"]:
        name = r["role"] if r["role"] == r["from"] else f"{r['from']} -> {r['role']}"
        lines.append(f"  {name}: {r['id']} {r['result']}" + "".join(
            f"{sep}{r[k]}" for sep, k in ((", ", "says"), ("; ", "link")) if r.get(k)))
    if rep["conflicts"]:
        lines.append("conflicts kept (use --force to replace): " + ", ".join(rep["conflicts"]))
    if rep["rejected"]:
        lines.append("REJECTED (no transcript found): " + ", ".join(rep["rejected"]))
    return "\n".join(lines)
