"""A worker chat that Claude Code gave up on because its context keeps filling up.

Claude Code compacts a full chat. When the context is full again within a few turns, three times in a row, it stops
with "Autocompact is thrashing" and waits at its prompt. The ticket then stays in progress and the chat keeps its
place. The Home ticker (`tick`) looks for that state in every project's worker chats:

- The sign is Claude Code's own error record as the last thing said in the transcript (`apiError`), never its words
  in a text: a chat that only reads or quotes the message has no such record.
- Uncommitted work is committed on the ticket's branch, in the ticket's own worktree only; git's ignore rules hold.
- It looks once more, stops exactly that chat, and puts the ticket back in the queue with a note of what there is.
- The second time for one ticket it is blocked instead, and the lead hears it.

A ticket's next chat is a fresh one (share.session_args asks `gave_up`): resumed, the full chat would die again.
The usual cause is a chat that starts too full, so `start_load` warns when a role's chats begin over half their limit.
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import signal
import subprocess
import sys
from pathlib import Path

ERROR = "autocompact_thrashing"
WAIT_SEC = 60               # the error must be the last word this long
TAIL = 1 << 20              # bytes of a transcript's end read
HEAD = 1 << 23              # bytes of its start read to find the first reply's token count
FIELD = "context_full"      # on the ticket: how often its chat ended this way
_seen: dict[str, tuple] = {}       # transcript -> (size, mtime) when it was last found alive
_measured: set[str] = set()        # transcripts whose start load is known


def gave_up(f: Path, typed: bool = False) -> _dt.datetime | None:
    """When this chat ended on the error, None = it did not, or something came after it. `typed`: a message typed
    into the chat afterwards, without a reply, does not count as something."""
    from agentrykit import asks
    try:
        records = asks._records(f, TAIL)
    except OSError:
        return None
    for o in reversed(records):
        if o.get("type") == "assistant":
            return asks._time(o.get("timestamp")) if o.get("isApiErrorMessage") and o.get("apiError") == ERROR else None
        if not typed and (o.get("type") == "user" or (o.get("attachment") or {}).get("type") == "queued_command"):
            return None
    return None


def _git(wt: Path, *args: str, timeout: float = 120) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=wt, capture_output=True, text=True, timeout=timeout,
                          stdin=subprocess.DEVNULL)


def save_work(root: Path, wt: Path | None, tid: str) -> str:
    """Commit what is uncommitted in the ticket's worktree on its branch; what was done, for the ticket's note."""
    from agentrykit._ccommon import ticket_branch
    if wt is None or wt.resolve() == Path(root).resolve():
        return "it had no worktree of its own, so nothing was committed"
    try:
        if _git(wt, "symbolic-ref", "--short", "HEAD").stdout.strip() != ticket_branch(tid):
            return f"its worktree {wt} is not on the ticket's branch, so nothing was committed"
        dirty = _git(wt, "status", "--porcelain").stdout.splitlines()
        if not dirty:
            return "no uncommitted work"
        for name in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply"):
            if (wt / _git(wt, "rev-parse", "--git-path", name).stdout.strip()).exists():
                return f"{len(dirty)} uncommitted file(s) left as they are in {wt}: a merge or rebase is under way there"
        for args in (("add", "-A"), ("commit", "-q", "-m", f"wip: {tid}, saved by the kit when its chat's context was full")):
            r = _git(wt, *args)
            if r.returncode:
                why = ((r.stderr or r.stdout).strip().splitlines() or ["?"])[-1]
                return f"{len(dirty)} uncommitted file(s) are still in {wt}: git {args[0]} failed ({why[:160]})"
        head = _git(wt, "rev-parse", "--short", "HEAD").stdout.strip()
        names = ", ".join(x[3:] for x in dirty[:8]) + (", ..." if len(dirty) > 8 else "")
        return f"uncommitted work saved as {head} (unfinished, {len(dirty)} file(s): {names})"
    except (OSError, subprocess.SubprocessError) as e:
        return f"saving its work failed ({type(e).__name__}); it is still in {wt}"


def _commits(wt: Path | None, main: str, since: str) -> str:
    """The branch's newest commits made since the ticket was created: it may start from another branch than main."""
    if wt is None:
        return ""
    try:
        r = _git(wt, "log", "--oneline", "--no-decorate", "-n", "6", f"--since={since}", f"{main}..HEAD")
    except (OSError, subprocess.SubprocessError):
        return ""
    return "; ".join(x[:90] for x in r.stdout.splitlines())


def _pid(pane: str, tid: str) -> int:
    """The claude process of this pane, if the kit started it for this ticket and it is still there."""
    from agentrykit import launch as L
    fmt = L.SEP.join(["#{pane_pid}", "#{" + L.OPT_TICKET + "}", "#{" + L.OPT_PID + "}"])
    pid, ticket, own = (L.tmux("display-message", "-p", "-t", pane, fmt).rstrip("\n").split(L.SEP) + ["", ""])[:3]
    if ticket != tid:
        raise L.LaunchError(f"pane {pane} now belongs to {ticket or 'no ticket'}")
    return L.retire_target({"pid": pid, "ticket": ticket, "ak_pid": own})


def _merging(root: Path, cfg: dict, tid: str) -> bool:
    """Does a merge of this ticket hold or wait for the gate? Its chat may be its parent: leave both alone."""
    from agentrykit import board as B
    from agentrykit import slots
    gate = slots.status(root, cfg, nice_over=False).get("gate") or {}
    ids = {tid, B.shown(tid, B.key_of(root))}
    return any(ids & set(str(e.get("label", "")).split()) for e in [*gate.get("holders", []), *gate.get("waiting", [])])


def _stop(root: Path, state: Path, pid: int, tid: str) -> None:
    """End this one process now; the helper `ak retire` uses then starts what is queued in the free place."""
    from agentrykit import launch as L
    why = "its context was full"
    L.note_pane_end(state, "chat_stopped", pid=str(pid), by="ak", why=why, ticket=tid)
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    subprocess.Popen([sys.executable, "-m", "agentrykit", "retire", "--finish", str(pid), "--delay", "3", "--why", why],
                     cwd=root, start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, env={**os.environ, "PYTHONPATH": L._kit_pythonpath(),
                                                     "AGENTRYKIT_ROOT": str(root), "AGENTRYKIT_STATE_DIR": str(state)})


def clear(root: Path, cfg: dict, state: Path, w: dict, f: Path, wt: Path | None) -> str:
    """Save, look again, stop, requeue (or block). "" = the chat is not dead after all, or not ours to stop."""
    from agentrykit import board as B
    from agentrykit import watcher as W
    tid, pane, board = w["ticket"], w["pane"], B.board_for(root, cfg)

    def ours() -> dict | None:
        t = board.get(tid)
        return t if t["status"] == "in-progress" and (t.get("claim") or {}).get("pane") == pane else None

    if not ours() or _merging(root, cfg, tid):
        return ""
    pid = _pid(pane, tid)
    saved = save_work(root, wt, tid)
    at, t = gave_up(f), ours()
    if not at or not t or _pid(pane, tid) != pid:
        return ""
    n = int(t.get(FIELD) or 0) + 1
    main = (cfg.get("project") or {}).get("main_branch") or "main"
    commits, point = _commits(wt, main, t["created"]), (t.get("checkpoint") or {}).get("text", "")
    note = (f"its chat ended at {at.astimezone():%H:%M}: its context was full again right after each compaction. {saved}"
            + (f". Latest commits on its branch: {commits}" if commits else "")
            + (f". Last checkpoint: {point[:400]}" if point else ""))
    if n >= 2:
        board.update(tid, status="blocked", by="ak", **{FIELD: 0},
                     note=f"{note}. That is the second time for this ticket, so no new chat was started. Lead: make it "
                          "smaller, or name the exact line ranges to read, then requeue it")
    else:
        board.update(tid, by="ak", **{FIELD: n})
        board.requeue(tid, f"{note}. A fresh chat goes on from here: read files in parts", by="ak")
    _stop(root, state, pid, tid)
    if n >= 2:
        shown = B.shown(tid, B.key_of(root))
        roles = cfg.get("roles") or {}
        W.say(root, cfg, f"{shown} is blocked: its chat ran out of context for the second time. {saved}. Make the "
                         "ticket smaller, or name the exact line ranges to read, then requeue it.",
              ["lead" if "lead" in roles else "assistant"], "ak")
        return f"{tid}: its chat's context was full for the second time; stopped it, blocked the ticket, told the lead"
    return f"{tid}: its chat's context was full; stopped it and requeued the ticket for a fresh chat ({saved})"


# ---------------------------------------------------------------- how full a chat starts
def first_tokens(f: Path) -> int:
    """The context of the chat's first reply, in tokens: what it carries before it has done anything. 0 = none yet."""
    with open(f, "rb") as fh:
        for line in fh.read(HEAD).split(b"\n"):
            if b'"usage"' not in line:
                continue
            try:
                u = json.loads(line)["message"]["usage"]
                n = sum(int(u.get(k) or 0) for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
            if n:
                return n
    return 0


def started(f: Path) -> _dt.datetime | None:
    """When the chat began: the first time in its transcript."""
    from agentrykit import asks
    with open(f, "rb") as fh:
        for line in fh.read(HEAD).split(b"\n"):
            if b'"timestamp"' in line:
                try:
                    t = asks._time(json.loads(line).get("timestamp"))
                except (ValueError, AttributeError):
                    continue
                if t:
                    return t
    return None


def _load() -> dict:
    from agentrykit import asks
    try:
        return json.loads((asks.home_dir() / "start-load.json").read_text())
    except (OSError, ValueError):
        return {}


def _save(d: dict) -> None:
    from agentrykit import asks
    from agentrykit import util
    util.atomic_write(asks.home_dir() / "start-load.json", json.dumps(d, indent=1) + "\n")


def note_settings(key: str, cfg: dict, now: _dt.datetime) -> None:
    """Remember when the settings that fill a role's chats last changed. By content: the kit rewrites config.toml."""
    d = _load()
    rows, dirty = d.setdefault(key, {}), False
    for role, r in (cfg.get("roles") or {}).items():
        now_set = json.dumps([(cfg.get("launch") or {}).get("worker_plugins_off") or [],
                              *(r.get(k) for k in ("autocompact", "mcp", "connectors", "tools"))])
        row = rows.setdefault(role, {})
        if row.get("settings") != now_set:
            if "settings" in row:
                row["changed"] = now.isoformat(timespec="seconds")
            row["settings"], dirty = now_set, True
    if dirty:
        _save(d)


def _changed(root: Path, role: str, row: dict) -> _dt.datetime | None:
    """The last change of the role's brief or of its settings; None = none known."""
    from agentrykit import asks
    from agentrykit import roles
    at = [asks._time(row.get("changed"))]
    for f in (roles.user_role_path(role), roles.project_role_path(root, role)):
        if f.is_file():
            at.append(_dt.datetime.fromtimestamp(f.stat().st_mtime).astimezone())
    return max((t for t in at if t), default=None)


def start_load(key: str, name: str, cfg: dict, role: str, f: Path, root: Path) -> str:
    """Record what the role's chats start with (`_home/start-load.json`); over half the limit is said once.
    A chat from before the last change of the role's brief or settings says nothing about the next one."""
    from agentrykit import asks
    from agentrykit import launch as L
    if str(f) in _measured:
        return ""
    n = first_tokens(f)
    if not n:
        return ""
    _measured.add(str(f))
    limit = int(L.autocompact((cfg.get("roles") or {}).get(role, {}).get("autocompact")).rstrip("k"))
    d = _load()
    row = d.setdefault(key, {}).setdefault(role, {})
    changed, began = _changed(root, role, row), started(f)
    if changed and began and began < changed:
        return ""
    told_at = asks._time(row.get("told_at"))
    over = n > limit * 1000 / 2
    say = over and (row.get("told") != limit or bool(changed and (not told_at or told_at < changed)))
    row.update(tokens=n, limit_k=limit, told=limit if over else 0)
    if say:
        row["told_at"] = began.isoformat(timespec="seconds") if began else ""
    _save(d)
    if not say:
        return ""
    text = (f"{name}: its {role} chats start with {n // 1000}k tokens, over half their limit of {limit}k, so little room "
            f"is left to work. Shorten the role's brief or the project's memory, or raise roles.{role}.autocompact.")
    asks.tell_home("ak", text)
    return text


def tick(now: _dt.datetime | None = None) -> list[str]:
    """One pass over every project's worker chats in the cockpit."""
    from agentrykit import board as B
    from agentrykit import launch as L
    from agentrykit import registry as R
    from agentrykit import share
    from agentrykit import worktree as WT
    now = now or _dt.datetime.now().astimezone()
    did: list[str] = []
    for p in R.load():
        if p.missing:
            continue
        cfg = B.kit_config(p.root)
        state = B.kit_state_dir(p.root, cfg)
        note_settings(p.key, cfg, now)
        for w in L.parse_panes(L.panes(cfg) or []):
            try:
                key = f"{w['role']}:{w['ticket']}"
                if not share.chat_file(state, key).is_file():
                    continue
                sid, dirs, _ = share._chat_dirs(state, cfg, w["role"], w["ticket"], dict(os.environ))
                own = WT.find_for_ticket(p.root, w["ticket"])
                wt = Path(own["path"]) if own else None
                files = [x for x in (share.transcript(d, wt or p.root, sid) for d in dict.fromkeys(dirs)) if x.is_file()]
                if not files:
                    continue
                f = max(files, key=lambda x: x.stat().st_mtime)
                line = start_load(p.key, p.name, cfg, w["role"], f, p.root)
                if line:
                    did.append(line)
                st = f.stat()
                if _seen.get(str(f)) == (st.st_size, st.st_mtime):
                    continue
                at = gave_up(f)
                if not at:
                    _seen[str(f)] = (st.st_size, st.st_mtime)
                elif (now - at).total_seconds() >= WAIT_SEC:
                    line = clear(p.root, cfg, state, w, f, wt)
                    if line:
                        did.append(f"{p.name}: {line}")
            except Exception as e:  # noqa: BLE001 - one odd chat must not hide the others
                did.append(f"{p.name}: looking at {w.get('ticket')}'s chat failed: {type(e).__name__}: {e}")
    return did
