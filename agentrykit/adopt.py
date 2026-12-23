"""`ak lead adopt <role> [chat]`: a Claude Code chat the owner has used for ages becomes a role's own chat:
it knows far more about the project than a new chat would.

The chat keeps its id and its whole history. The kit:
1. finds its transcript (`<Claude config dir>/projects/<folder>/<id>.jsonl`), also when it was started in
   another folder, and gives it a name under this project's folder (a hard link: one file);
2. keeps the role's old chat id in `<state>/chats/<role>.before-adopt-<time>` (nothing is deleted);
3. makes the id the role's chat (`<state>/chats/<role>`);
4. restarts the role on it with a first message that says what changed: from now on the chat works the kit's
   way (tickets, roles, the channel).

The role's chat it replaces, and any chat named with `--catch-up` (an id, or a project: its same role's chat),
hold the latest work. Their recent talk goes into one catch-up file the first message points to.

A chat that is open somewhere is refused: close it first (/exit), so it is never open twice.
With no chat given it lists this project's chats, newest first (the kit's own left out).
The owner runs it (a terminal, or their own Claude chat outside the kit), or the project's top chat (assistant or
lead) on the owner's word; never a kit worker or reviewer.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from agentrykit import logins, share


class AdoptError(Exception):
    pass


def _title(f: Path, limit: int = 90) -> str:
    """The chat's first words from a person (its first user message), for the list."""
    try:
        with f.open(errors="replace") as fh:
            for n, line in enumerate(fh):
                if n > 400:
                    break
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if d.get("type") != "user" or d.get("isMeta"):
                    continue
                c = (d.get("message") or {}).get("content")
                text = c if isinstance(c, str) else " ".join(
                    x.get("text", "") for x in c or [] if isinstance(x, dict) and x.get("type") == "text")
                text = " ".join(text.split())
                if text and not text.startswith("<"):
                    return text[:limit]
    except OSError:
        pass
    return ""


def _text(d: dict) -> str:
    c = (d.get("message") or {}).get("content")
    if isinstance(c, str):
        return c
    return "\n".join(x.get("text", "") for x in c or [] if isinstance(x, dict) and x.get("type") == "text")


def _local(iso: str) -> str:
    import datetime as dt
    try:
        return f"{dt.datetime.fromisoformat(iso.replace('Z', '+00:00')).astimezone():%d %b %H:%M}"
    except ValueError:
        return ""


def digest(f: Path, limit: int = 30000) -> str:
    """The chat's latest talk (the owner's words and the chat's replies, no tool calls), newest last, <= limit."""
    from collections import deque
    turns: deque = deque(maxlen=600)
    try:
        with Path(f).open(errors="replace") as fh:
            for line in fh:
                if '"tool_result"' in line or '"progress"' in line[:200]:     # quick skip of the bulk
                    continue
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                kind = d.get("type")
                if kind not in ("user", "assistant") or d.get("isMeta") or d.get("isSidechain"):
                    continue
                t = _text(d).strip()
                if not t or (kind == "user" and t.startswith("<") and not t.startswith("<channel")):
                    continue
                who = "Owner" if kind == "user" else "Chat"
                if turns and turns[-1][0] == who:
                    turns[-1] = (who, turns[-1][1] + "\n\n" + t, turns[-1][2])
                else:
                    turns.append((who, t, _local(d.get("timestamp") or "")))
    except OSError:
        return ""
    out, size = [], 0
    for who, t, at in reversed(turns):
        if len(t) > 4000:
            t = t[:4000] + " [...]"
        block = f"**{who}** ({at}):\n{t}\n"
        if size + len(block) > limit:
            break
        out.append(block)
        size += len(block)
    return "\n".join(reversed(out))


def catch_up(state: Path, role: str, sources: list[tuple[str, Path]]) -> Path | None:
    """One file with the latest talk of each source chat (label, transcript); None when there is none."""
    parts = []
    for label, f in sources:
        d = digest(f)
        if d:
            parts.append(f"## {label}\n\n{d}")
    if not parts:
        return None
    out = Path(state) / "chats" / f".adopt-catchup-{role}.md"
    out.write_text("# Catch-up: the latest work, newest last\n\n" + "\n\n".join(parts) + "\n")
    return out


def held_ids(state: Path) -> set[str]:
    d = Path(state) / "chats"
    out = set()
    for f in d.glob("*") if d.is_dir() else []:
        try:
            out.add(f.read_text().strip())
        except OSError:
            pass
    return out


def candidates(root, dirs: list[Path], state: Path) -> list[dict]:
    """This project's chats, newest first: {id, account, file, when, size, title}."""
    held = held_ids(state)
    best: dict[str, dict] = {}
    for a in dict.fromkeys(Path(x) for x in dirs):
        folder = a / "projects" / share.project_dir(root)
        for f in folder.glob("*.jsonl") if folder.is_dir() else []:
            sid = f.stem
            if sid in held or not share._UUID.match(sid):
                continue
            st = f.stat()
            if sid not in best or st.st_mtime > best[sid]["when"]:
                best[sid] = {"id": sid, "account": str(a), "file": str(f), "when": st.st_mtime, "size": st.st_size}
    rows = sorted(best.values(), key=lambda r: -r["when"])
    for r in rows:
        r["title"] = _title(Path(r["file"]))
    return rows


def find(sid: str, dirs: list[Path]) -> Path | None:
    """The newest transcript of chat `sid`, in any project folder."""
    files = [f for a in dict.fromkeys(Path(x) for x in dirs) for f in (a / "projects").glob(f"*/{sid}.jsonl")]
    return max(files, key=lambda f: f.stat().st_mtime) if files else None


def adopt(root, state: Path, dirs: list[Path], role: str, sid: str, now=time.time, is_claude=None) -> dict:
    """Make chat `sid` the role's own chat. Returns {id, previous, from, backup}. Raises AdoptError."""
    sid = sid.strip().lower()
    if not share._UUID.match(sid):
        raise AdoptError(f"{sid!r} is not a chat id (a uuid; `ak lead adopt {role}` lists them)")
    accts = list(dict.fromkeys(Path(a) for a in dirs))
    src = find(sid, accts)
    if src is None:
        raise AdoptError(f"no chat {sid} in {', '.join(map(str, accts)) or 'any Claude config dir'}")
    live = share.open_elsewhere(accts, sid, is_claude)
    if live:
        raise AdoptError(f"chat {sid} is open right now (process {live[0]} on {live[1]}): close it with /exit, "
                         "then run this again")
    acct = src.parents[2]
    dest = share.transcript(acct, root, sid)
    if dest != src and not dest.exists():          # started in another folder: a name under this project's too
        dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.link(src, dest)
        sub = src.with_suffix("")
        if sub.is_dir() and not dest.with_suffix("").exists():
            dest.with_suffix("").symlink_to(sub)
    f = share.chat_file(state, role)
    prev = f.read_text().strip() if f.is_file() else ""
    backup = ""
    if prev and prev != sid:
        b = f.with_name(f"{f.name}.before-adopt-{int(now())}")
        b.write_text(prev + "\n")
        backup = str(b)
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_name(f.name + ".tmp")
    tmp.write_text(sid + "\n")
    os.replace(tmp, f)
    logins.get().link_chat(accts, root, sid, src)
    return {"id": sid, "previous": prev, "from": str(src), "backup": backup}


def message(project: str, role: str, catchup: Path | None = None) -> str:
    extra = (f" Before that, read {catchup}: the latest talk from the chats that held this work until now, so you "
             "know what is going on today; it is newer than this chat's own history.") if catchup else ""
    return (f"This chat is now {project}'s {role} in AgentryKit: the owner adopted it, so it is your same chat with "
            "all its history. From now on work the AgentryKit way: work goes through tickets on the board, run by "
            f"the team's roles, and you talk to them on the channel. Read your {role} role's start steps (your "
            "notes file, `ak board list`, `ak channel read`), then tell the owner in one line that you've taken "
            "over and what you'll keep from this chat's earlier work." + extra)


def _fmt_when(t: float) -> str:
    import datetime as dt
    return f"{dt.datetime.fromtimestamp(t):%d %b %H:%M}"


def cmd(a, root: Path, cfg: dict, state: Path) -> int:
    import subprocess
    import sys
    from agentrykit import owner
    who = owner.chat_role()
    if who and who != "chat" and not owner.top_chat_role():      # a kit worker or reviewer: never
        print(f"ak lead adopt: for the owner or the top chat (assistant or lead), not the {who} chat", file=sys.stderr)
        return 2
    role = a.role
    if role not in (cfg.get("roles") or {}):
        print(f"ak lead adopt: no role {role!r} here", file=sys.stderr)
        return 2
    accts = logins.get().chat_dirs(cfg, Path.home(), usable=True)
    if not a.chat:
        rows = candidates(root, accts, state)
        if not rows:
            print("no other Claude chats in this project's folder; give a chat id to adopt one "
                  "started elsewhere")
            return 0
        print(f"chats in {root} (newest first); adopt one with: ak lead adopt {role} <id>")
        for r in rows[:15]:
            print(f"  {r['id']}  {_fmt_when(r['when'])}  {r['size'] // 1024:>6} KB  {r['title'] or '(no text)'}")
        return 0
    sources = []
    for c in getattr(a, "catch_up", None) or []:
        if share._UUID.match(c.strip().lower()):
            f = find(c.strip().lower(), accts)
            label = f"chat {c}"
        else:
            from agentrykit import config as C, registry as R
            try:
                p = R.resolve(c)
                sid = share.chat_file(C.load(p.root).state_dir, role).read_text().strip()
            except Exception as e:      # noqa: BLE001 - any bad name is the owner's to fix
                print(f"ak lead adopt: --catch-up {c}: {e}", file=sys.stderr)
                return 2
            f, label = find(sid, accts), f"{p.name}'s {role} (chat {sid})"
        if f is None:
            print(f"ak lead adopt: --catch-up {c}: no such chat", file=sys.stderr)
            return 2
        sources.append((label, f))
    try:
        got = adopt(root, state, accts, role, a.chat)
    except (AdoptError, OSError) as e:
        print(f"ak lead adopt: {e}", file=sys.stderr)
        return 2
    print(f"{role}: now chat {got['id']}" + (f" (was {got['previous']}; kept in {got['backup']})" if got["backup"] else ""))
    if a.no_restart:
        print(f"it takes over at the {role}'s next start (ak lead restart {role})")
        return 0
    if got["previous"]:
        f = find(got["previous"], accts)
        if f is not None:
            sources.insert(0, (f"{root.name}'s {role} until now (chat {got['previous']})", f))
    cu = catch_up(state, role, sources)
    if cu:
        print(f"catch-up for the adopted chat: {cu}")
    msg = Path(state) / "chats" / f".adopt-message-{role}"
    msg.write_text(message(root.name, role, cu))
    argv = [sys.executable, "-m", "agentrykit", "lead", "restart", role, "--message-file", str(msg)]
    if who == role or (who and owner.top_chat_role() == role):   # restarting the very chat that runs this
        subprocess.Popen(["sh", "-c", 'sleep 5; exec "$@"', "ak-adopt", *argv], cwd=root, start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        print(f"this chat stops in 5 s and the {role} comes back as the adopted chat; stop now")
        return 0
    return subprocess.run(argv, cwd=root).returncode


def add_parser(s) -> None:
    """`ak lead adopt`."""
    ad = s.add_parser("adopt", help="make an existing Claude chat (one you've used for ages) this role's own chat; "
                                    "no id: list this project's chats")
    ad.add_argument("role")
    ad.add_argument("chat", nargs="?", default="", help="the chat's id (a uuid); none: list them")
    ad.add_argument("--no-restart", action="store_true", help="take over at the role's next start instead of now")
    ad.add_argument("--catch-up", action="append", default=[], metavar="CHAT|PROJECT",
                    help="also give it this chat's latest talk (an id, or a project: its same role's chat); "
                         "the chat it replaces is always given")
