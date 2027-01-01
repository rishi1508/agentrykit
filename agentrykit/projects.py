"""`ak projects list|add|remove|rename|priority|pause|resume|act|say|trust`: the machine registry,
rename everywhere (agentrykit/rename.py) and main's direct actions in a project.

`list` reads each project's board directly (no ticker yet).

`act <project> board add|set|requeue|claim ...` runs the board verb as "<main name> (main)" and, for every
change, (a) notes `[main] <verb> <args>` on the ticket (a new ticket gets `from: main`), (b) appends
{at, by, verb, args, ticket, before, after} to <state>/logs/direct-actions.jsonl, (c) logs a
`direct_action` event, which the project's watcher turns into one line for its top chat.
`say <project> [<role>|T-<n>] "message"` types into that chat's live pane; a message for a stopped top
chat waits in _home/outbox/<project key>/<role> (the machine ticker starts the chat). A worker is
never started just to receive a message, so `say` to a stopped worker is refused. Both are logged.
`trust <project> [--yes --reason "<why>"]` prints the commands in that project's config that
wait for approval; with --yes, from any chat or the owner's terminal, it approves exactly
those, logs who, when, each command and its hash and the reason (a `trust_approved` event, the task pane's
"Accepted for you" list, logs/direct-actions.jsonl) and tells the project's top chat with `say`. Plain
`ak trust --yes --reason "<why>"` does the same for the project it runs in (agentrykit/trust.py).
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as _dt
import json
import os
import re
import shlex
import signal
import sys
import time
import uuid
from pathlib import Path

from agentrykit import registry as R
from agentrykit import util

OPEN = ("new", "triaged")


def board_counts(root: Path) -> dict:
    """Ticket counts and last activity straight from a project's board files."""
    from agentrykit import board as B
    try:
        tickets = B.board_for(root).all()
    except OSError:
        tickets = []
    c = {"open": 0, "in-progress": 0, "blocked": 0, "review": 0}
    workers = set()
    for t in tickets:
        s = t.get("status")
        if s in OPEN:
            c["open"] += 1
        elif s in c:
            c[s] += 1
        if s == "in-progress" and t.get("owner"):
            workers.add(t["owner"])
    c["workers"] = len(workers)
    c["last"] = max((t.get("updated", "") for t in tickets), default="")
    return c


def rows() -> list[dict]:
    out = []
    for p in R.load():
        row = {"key": p.key, "name": p.name, "root": str(p.root), "priority": p.priority,
               "paused": p.paused, "missing": p.missing, "parent": p.parent}
        if not p.missing:
            row.update(board_counts(p.root))
        out.append(row)
    return out


def _when(iso: str) -> str:
    return iso[:16].replace("T", " ") if iso else "-"


def render(rs: list[dict]) -> str:
    if not rs:
        return "no projects registered (`ak init` in a project, or `ak projects add <path>`)"
    head = ("NAME", "PRIORITY", "OPEN", "ACTIVE", "BLOCKED", "REVIEW", "WORKERS", "LAST ACTIVITY")
    table = [head]
    for r in rs:
        prio = r["priority"] + (" (paused)" if r["paused"] else "")
        if r["missing"]:
            table.append((r["name"], prio, "-", "-", "-", "-", "-",
                          f"missing: {r['root']} (moved? run `ak projects relink` in its new folder)"))
        else:
            table.append((r["name"], prio, str(r["open"]), str(r["in-progress"]), str(r["blocked"]),
                          str(r["review"]), str(r["workers"]), _when(r["last"])))
    w = [max(len(row[i]) for row in table) for i in range(len(head))]
    return "\n".join("  ".join(c.ljust(w[i]) for i, c in enumerate(row)).rstrip() for row in table)


# ---------- a moved folder (relink) ----------

def _state_of(key: str) -> Path:
    return util.xdg_state_home() / util.APP / key


def _ticket_count(state: Path) -> int:
    from agentrykit import board as B
    try:
        return len(B.Board(state).all())
    except OSError:
        return 0


def moved_from(root: Path) -> R.Project | None:
    """The registry row this folder used to be, when the folder was moved or renamed on disk: a row whose
    own folder is gone, with this project's name (or folder name), and whose state is still there. A
    project's state is filed under its folder's path, so after a move the board looks empty until
    `ak projects relink`."""
    if util.state_override(root) or not R.exists():
        return None
    root = R._main_root(root)
    if not util.config_path(root).is_file():
        return None
    key, names = util.project_id(root), {R._config_name(root).lower(), root.name.lower()}
    hits = [p for p in R.load() if p.missing and p.key != key and not p.root.exists()
            and (p.name.lower() in names or p.root.name.lower() in names) and _state_of(p.key).is_dir()]
    return hits[0] if len(hits) == 1 else None


def _close_old_session(old_key: str) -> list[str]:
    """The cockpit still running under the old folder's key (its session name follows the path): close it, as
    `ak stop` does; `ak up` in the new folder starts the team again."""
    from agentrykit import launch as L
    name = "agentrykit-" + re.sub(r"[^A-Za-z0-9_-]+", "-", old_key)
    try:
        if L._has(name):
            L.kill_session(name)
            return [f"closed the cockpit still running for the old folder ({name}); `ak up` starts it here"]
    except OSError:   # no tmux here, so no cockpit either
        return []
    except L.LaunchError as e:
        return [f"the old cockpit {name} was not closed: {e}"]
    return []


def relink(name: str | None, path: Path) -> list[str]:
    """Bring a moved project's board, state and registry row to its new folder. Returns what it did."""
    root = R._main_root(Path(path).expanduser())
    if not util.config_path(root).is_file():
        raise R.RegistryError(f"{root} has no {util.KIT_DIR}/{util.CONFIG_NAME}; give the project's new folder")
    key = util.project_id(root)
    if name:
        old = R.resolve(name)
        if old.key == key:
            return []
        if old.root.exists() and not old.missing:
            raise R.RegistryError(f"{old.name} is still at {old.root}; nothing moved")
    else:
        old = moved_from(root)
        if old is None:
            return []
    src, dst, did = _state_of(old.key), _state_of(key), []
    did += _close_old_session(old.key)
    if src.is_dir():
        if dst.exists():
            n = _ticket_count(dst)
            if n:
                raise R.RegistryError(
                    f"{root} already has {n} ticket{'s' if n != 1 else ''} of its own in {dst}; "
                    f"the old board is in {src}. Move one of the two folders away yourself, then run this again")
            aside = dst.with_name(f"{dst.name}.before-relink-{_dt.datetime.now():%Y%m%d-%H%M%S}")
            dst.rename(aside)
            did.append(f"set the empty state made at the new place aside: {aside}")
        dst.parent.mkdir(parents=True, exist_ok=True)
        src.rename(dst)
        did.append(f"moved the board and state: {src} -> {dst}")
        from agentrykit import watcher
        try:   # its pid file moved with the state; the old watcher still reads the old folder
            msg = watcher.stop(root)
            if "not running" not in msg:
                did.append(msg)
        except Exception as e:  # noqa: BLE001 - say it and carry on, as `ak stop` does
            did.append(f"the old watcher was not stopped: {e}")
    p = R.rekey(old.key, root)
    did.insert(0, f"{p.name}: was {old.root}, now {root}")
    r = util.run(["git", "-C", str(root), "worktree", "repair"], check=False)
    if r.returncode == 0 and (r.stdout or r.stderr).strip():
        did.append("repaired the links of its worktrees")
    return did


# ---------- direct actions ----------

ACT_VERBS = ("add", "set", "requeue", "claim")
_SNAP_SKIP = ("notes", "attachments", "checkpoint", "claim")


class ActError(Exception):
    pass


def main_name() -> str:
    """Who main is on a board: "<its name> (main)"; "main" until `ak home` asked for a name."""
    try:
        name = str(R.home().get("assistant_name") or "").strip()
    except R.RegistryError:
        name = ""
    return f"{name} (main)" if name else "main"


def signer() -> str:
    """Who a message is from. Only main (or the owner at a plain shell) signs as main; a project's chat that
    runs `ak projects say` signs with its own name, so it cannot speak as main in another project."""
    import os
    from agentrykit import owner
    role = owner.chat_role() or ""          # env -u AGENTRYKIT_ROLE does not make a worker main
    if role == "chat":                      # a script of Home's that dropped the variables is still Home
        role = owner.kit_role_above() or role
    if role in ("", "main"):
        return main_name()
    return os.environ.get("AGENTRYKIT_NAME", "").strip() or role


def home_dir() -> Path:
    from agentrykit import util
    return util.xdg_state_home() / util.APP / "_home"


def _project(text: str) -> R.Project:
    p = R.resolve(text)
    if p.missing:
        raise ActError(f"{p.name}: {p.root} no longer holds an AgentryKit project (`ak projects list`)")
    return p


def _audit(root: Path, entry: dict) -> None:
    from agentrykit import _ccommon as K
    f = K.state_dir(root) / "logs" / "direct-actions.jsonl"
    f.parent.mkdir(parents=True, exist_ok=True)
    with K.file_lock(f.with_suffix(".lock")):
        with f.open("a") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n")


def _snap(t: dict | None) -> dict | None:
    return None if t is None else {k: v for k, v in t.items() if k not in _SNAP_SKIP}


def _verb_parser() -> argparse.ArgumentParser:
    """The same verbs and options as `ak board`, so main's commands read exactly like a worker's."""
    from agentrykit import board as B
    p = argparse.ArgumentParser(prog="ak projects act <project> board", exit_on_error=False)
    s = p.add_subparsers(dest="verb", metavar="|".join(ACT_VERBS))
    B._register_verbs(s, only=ACT_VERBS)
    return p


def main_only(what: str) -> None:
    """Acting on another project's board, or forgetting a project, is main's or the owner's: never a
    project's chat, even with its variables scrubbed."""
    from agentrykit import owner
    role = owner.chat_role()
    if role and role != "main":
        raise ActError(f"{what} is for main or the owner, not {'a chat' if role == 'chat' else 'the ' + role + ' chat'}"
                       "; use `ak board` in your own project, or `ak projects say` to ask")


def act(project: str, verb: str, args: list[str]) -> dict:
    """Run one board verb in `project` as main. Returns the ticket after the change."""
    from agentrykit import _ccommon as K
    from agentrykit import board as B
    from agentrykit import akd
    if verb not in ACT_VERBS:
        raise ActError(f"main may only {', '.join(ACT_VERBS)} on a board (got {verb!r})")
    if akd.agent_side():          # strict tier: akd decides by the launch's role and logs the write
        try:
            a = _verb_parser().parse_args([verb, *args])
        except (argparse.ArgumentError, SystemExit) as e:
            raise ActError(f"board {verb}: {e}") from None
        return akd._ask(akd.write_request(verb, a, project=project))["ticket"]
    main_only("ak projects act")
    p = _project(project)
    try:
        a = _verb_parser().parse_args([verb, *args])
    except (argparse.ArgumentError, SystemExit) as e:
        raise ActError(f"board {verb}: {e}") from None
    try:
        B.chat_check(a, verb, B.kit_config(p.root))
    except B.BoardError as e:
        raise ActError(str(e)) from None
    by = main_name()
    board = B.board_for(p.root)
    if verb == "add":
        title = a.title or a.title_pos
        if not title:
            raise ActError('a title is needed: ak projects act <project> board add "<what>" (or --title)')
        before = None
        t = board.add(a.role, title, a.scope or "", a.details or "", a.priority, a.model or "",
                      a.category or "", "main", a.status, by=by)
    else:
        a.id = B.norm_id(a.id, board.key)        # ACME-12, T-12 or 12; another project's key is refused
        before = board.get(a.id)
        if verb == "set":
            board.update(a.id, status=a.status, note=a.note, checkpoint=a.checkpoint, title=a.title, scope=a.scope,
                         details=a.details, priority=a.priority, model=a.model, owner=a.owner, role=a.role, by=by,
                         ask_owner=a.ask_owner)
        elif verb == "requeue":
            board.requeue(a.id, a.note or "", by=by)
        else:
            board.claim(a.id, a.owner or by, by=by)
    line = shlex.join([verb, *args])
    t = board.update(t["id"] if verb == "add" else a.id, note=f"[main] {line}", by=by)
    _audit(p.root, {"at": K.iso(), "by": by, "verb": verb, "args": args, "ticket": t["id"],
                    "before": _snap(before), "after": _snap(t)})
    K.log_event(p.root, "direct_action", by=by, verb=verb, args=line, ticket=t["id"], status=t["status"])
    return t


def _live_targets(cfg: dict, top: str, target: str) -> list[str]:
    """Pane ids of running chats `target` names: the top role, another role, or a ticket's worker."""
    from agentrykit import launch as L
    from agentrykit import watcher as W
    if target == top:
        pane = W.lead_pane(cfg)
        return [pane] if pane else []
    rows = L.panes(cfg) or []
    if target.startswith("T-"):
        return [r["pane"] for r in rows if r.get("ticket") == target]
    return [r["pane"] for r in rows if r.get("role") == target or (not r.get("role") and r.get("window") == target)]


def queue(key: str, role: str, by: str, text: str, **more) -> Path:
    """One line in a project's outbox; the machine ticker types it into the chat, and starts the chat for it."""
    from agentrykit import _ccommon as K
    box = home_dir() / "outbox" / key
    box.mkdir(parents=True, exist_ok=True)
    text = re.sub(r"\s*[\r\n]+\s*", " ", text).strip()
    with K.file_lock(box / ".lock"):
        with (box / role).open("a") as fh:
            fh.write(json.dumps({"at": K.iso(), "by": by, "text": text, **more}, ensure_ascii=False) + "\n")
    return box / role


URGENT_SEC, URGENT_GAP_SEC = 30.0, 2.5     # the sending command tries an urgent message again itself
NO_CHAT = "the chat is not running"


@contextlib.contextmanager
def _signals_held():
    """Ctrl-C, a kill or a closed terminal waits until this block is done: a message typed but still in the outbox
    would be typed a second time."""
    old = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT, signal.SIGTERM, signal.SIGHUP})
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, old)


def _insist(attempt) -> str:
    """Call `attempt` (returns "" when typed, else why not) every URGENT_GAP_SEC until it is typed, no chat runs or
    URGENT_SEC are over. Returns its last answer; Ctrl-C ends it between two tries."""
    end = time.monotonic() + URGENT_SEC
    why = None
    try:
        while True:
            with _signals_held():
                why = attempt()
            if why in ("", NO_CHAT) or time.monotonic() + URGENT_GAP_SEC > end:
                return why
            time.sleep(URGENT_GAP_SEC)
    except KeyboardInterrupt:
        if why is None:             # before the first try: nothing was queued or typed
            raise
        return why and f"{why} (stopped before the next try)"


def urgent(key: str, role: str, by: str, text: str, pane, queued, root: Path | None = None,
           cfg: dict | None = None, **more) -> str:
    """A message for a top chat that may not wait for the ticker. It is in the outbox, with an id, before the
    first try, so a stopped command loses nothing, and each try is the ticker's own delivery under the outbox lock:
    whoever types it takes it out, so it is never typed twice. `pane()` is the chat's pane now ("" = none);
    `queued(file)` logs the queueing. Returns "" when typed (by us or the ticker), else why it still waits."""
    from agentrykit import home_tick as HT
    from agentrykit import web
    if not web.message_ok(key, role, {"by": by}):
        raise ActError(f"not sent: {by!r} names the owner, and only the owner's own page can sign that")
    mid = uuid.uuid4().hex

    def waiting() -> dict | None:
        return next((m for m in outbox(key).get(role, []) if m.get("id") == mid), None)

    first = True

    def attempt() -> str:
        nonlocal first
        new, first = first, False
        if new:
            f = queue(key, role, by, text, urgent=True, id=mid, **more)
        try:
            if new:
                queued(f)
            now = pane()
            if waiting() and not now:
                return NO_CHAT
            if now:
                HT._deliver_outbox(key, role, now, root, cfg, urgent=True)
            m = waiting()
        except Exception as e:  # noqa: BLE001 - it is in the outbox: say why it waits, never "not sent"
            return f"{type(e).__name__}: {e}"
        if m is None or m.get("why"):
            return m["why"] if m else ""
        why = next((x["why"] for x in outbox(key).get(role, []) if x.get("why")
                    and (x.get("urgent") or x.get("pending"))), "not tried yet")
        return f"an earlier message goes first ({why})"
    return _insist(attempt)


def say(project: str, target: str | None, text: str, ask: bool = False, fyi: bool = False,
        reminder: bool = False, urgent: bool = False) -> str:
    """Send `text` to a chat of `project`. Returns "typed", "queued" (the top chat is stopped) or
    "queued: <why>" (it runs, but typing now would spoil a draft or land in copy-mode). `ask`: from Home to a top
    chat, it gets a number and waits for its answer (agentrykit.asks). `fyi`: a note, which starts no closed project.
    `reminder`: a chat's note to itself, signed so, which does start it: a script it left running often no
    longer knows whose it is, and would sign as Home's main chat. `urgent`: not typed at once, it is tried
    again here for URGENT_SEC, and then goes in before all others at the ticker's passes."""
    from agentrykit import board as B
    from agentrykit import roles as RO
    if not text.strip():
        raise ActError("an empty message")
    from agentrykit import akd
    if akd.agent_side():          # strict tier: akd writes the line, signed with the launch's name
        return akd.client_say(project, target, text, fyi and not reminder, urgent)
    p = _project(project)
    cfg = B.kit_config(p.root)
    top = RO.top_role(cfg)
    target = target or top
    if target.isdigit() or re.fullmatch(r"[A-Za-z][A-Za-z0-9]{0,15}-\d+", target):   # ACME-12, T-12 or 12
        target = B.norm_id(target, B.key_of(p.root))
    elif target != top and target not in (cfg.get("roles") or {}):
        raise ActError(f"{p.name} has no role {target!r} (roles: {', '.join(sorted(cfg.get('roles') or {}))})")
    by = "your own reminder" if reminder else signer()
    fyi = fyi and not reminder
    text = re.sub(r"\s*[\r\n]+\s*", " ", text).strip()      # one line: a carriage return would submit half of it
    from agentrykit import asks
    number = asks.ask(p.key, p.name, target, text) if ask and target in asks.ROLES and by == main_name() else 0
    try:
        return _send(p, cfg, top, target, by, asks.tagged(number, text) if number else text, fyi, urgent)
    except BaseException:
        if number:
            asks.unask(number)
        raise


def _send(p: R.Project, cfg: dict, top: str, target: str, by: str, text: str, fyi: bool = False,
          now: bool = False) -> str:
    from agentrykit import _ccommon as K
    from agentrykit import board as B
    from agentrykit import watcher as W
    panes = _live_targets(cfg, top, target)
    if len(panes) > 1:
        raise ActError(f"{len(panes)} {target} chats run in {p.name}; name the ticket ({B.key_of(p.root)}-<n>) instead")

    def log(after: dict) -> None:
        _audit(p.root, {"at": K.iso(), "by": by, "verb": "say", "args": [target, text], "ticket": target
                        if target.startswith("T-") else "", "before": None, "after": after})
    if now and panes and target == top:
        why = urgent(p.key, top, by, text, lambda: next(iter(_live_targets(cfg, top, top)), ""),
                     lambda f: log({"delivered": "queued", "where": str(f), "urgent": True}), p.root, cfg,
                     **({"fyi": True} if fyi else {}))
        return "typed" if not why else "queued" if why == NO_CHAT else f"queued: {why}"
    if now and panes:                 # a worker has no outbox: what is not typed in time is "not sent", as ever
        left_in = ""

        def attempt() -> str:
            nonlocal left_in
            ident = W.pane_ident(panes[0])
            r = W.type_message(panes[0], f"[{by}] {text}", cfg=cfg, pending=bool(left_in) and left_in == ident)
            if W.may_hold_ours(r):    # ours may sit on the line: Enter only from now on, never retyped
                left_in = ident
            return r
        why = _insist(attempt)
    else:
        why = W.type_message(panes[0], f"[{by}] {text}", cfg=cfg) if panes else ""
    if panes and not why:
        how, where = "typed", panes[0]
    elif target == top:
        more = {**({"fyi": True} if fyi else {}), **({"urgent": True} if now else {})}
        if W.may_hold_ours(why):      # ours may sit on the line: later Enter only, never retyped
            more["pending"] = True
        how, where = "queued", str(queue(p.key, target, by, text, **more))
    elif panes:
        raise ActError(f"not sent: {why} ({target} in {p.name}); try again shortly")
    else:
        raise ActError(f"no {target} chat is running in {p.name}; not sent (a worker is never started for a "
                       f"message; tell {top} instead)")
    after = {"delivered": how, "where": where}
    if why:
        after["why"] = why
    log(after)
    return f"{how}: {why}" if why and how == "queued" else how


def trust_actor(project: str) -> str:
    """Who approves for `ak projects trust --yes`: Home's main chat, any other chat, or the owner at their own terminal; the name goes in the logs. Strict mode only: a uid
    that is not the owner's is refused (the approval is the owner's own state)."""
    from agentrykit import owner, strict
    if strict.is_owner() is False:
        raise ActError("approving a project's commands writes the owner's own state; in strict mode this uid is "
                       f"not the owner's: the owner runs `ak projects trust {project} --yes` in their terminal")
    if owner.home_main():
        return main_name()
    return owner.who()


def trust(project: str, yes: bool = False, reason: str = "", out=print) -> int:
    """Print what waits in `project`'s config; with `yes`, approve exactly that set (never more: a command that
    changes after this read keeps its new hash unapproved), log it and tell the project's top chat."""
    from agentrykit import _ccommon as K
    from agentrykit import config as C
    from agentrykit import trust as T
    p = _project(project)
    cfg = C.load(p.root)
    waiting = T.untrusted(p.root, cfg)
    if not waiting:
        n = len(T.commands(cfg))
        out(f"{p.name}: nothing waits" + (f"; {n} command(s) approved" if n else "; its config runs no commands"))
        return 0
    out(f"{p.name}: {len(waiting)} command(s) wait for approval:")
    for k, v in waiting.items():
        out(f"  {k:<26} {v}")
    if not yes:
        out(f'nothing approved; to approve exactly these: ak projects trust {p.key} --yes --reason "<why>"')
        return 0
    by = trust_actor(p.name)
    reason = re.sub(r"\s+", " ", reason or "").strip() or "(no reason given)"
    T.approve_items(p.root, waiting)
    T._seen(p.root, cfg, by, waiting, reason=reason, post=False)
    _audit(p.root, {"at": K.iso(), "by": by, "verb": "trust", "args": [reason], "ticket": "", "before": None,
                    "after": {k: {"command": v, "sha256": T._hash(v)} for k, v in waiting.items()}})
    out(f"approved {len(waiting)} command(s) in {p.name} as {by}")
    msg = (f"{by} approved these commands in your config ({p.name}), reason: \"{reason}\": "
           + "; ".join(f"{k} = {v}" for k, v in waiting.items()) + ". They run now, until they change.")
    try:
        how = say(p.key, None, msg, fyi=True)
        out(f"told {p.name}'s top chat ({how})")
    except (ActError, R.RegistryError, OSError) as e:
        out(f"approved, but {p.name}'s top chat was not told: {e}")
    return 0


def outbox(key: str) -> dict[str, list[dict]]:
    """Queued messages for a project, by role (the machine ticker delivers and clears them)."""
    box = home_dir() / "outbox" / key
    out = {}
    if box.is_dir():
        for f in sorted(box.iterdir()):
            if f.is_file() and not f.name.startswith("."):
                out[f.name] = [json.loads(x) for x in f.read_text().splitlines() if x.strip()]
    return out


# ---------- CLI ----------

def _cmd_trust(a) -> int:
    return trust(a.name, a.yes, a.reason or "")


def _cmd_list(a) -> int:
    rs = rows()
    print(json.dumps(rs, indent=1) if a.json else render(rs))
    return 0


def _cmd_add(a) -> int:
    p, added = R.ensure(Path(a.path).expanduser(), a.priority, parent=a.parent)
    if not added and a.parent:
        p = R.set_parent(p.key, a.parent)
    under = f", under {R.resolve(p.parent).name}" if p.parent else ""
    print(f"registered {p.name} ({p.priority}{under})" if added else f"{p.name} is already registered{under}")
    return 0


def _cmd_set(a) -> int:
    p = R.set_parent(a.name, None if a.parent.lower() == "none" else a.parent)
    print(f"{p.name}: under {R.resolve(p.parent).name}" if p.parent else f"{p.name}: a top-level project")
    return 0


def _cmd_remove(a) -> int:
    main_only("ak projects remove")
    p = R.remove(a.name)
    print(f"forgot {p.name}; its .agentrykit/ and board are untouched (`ak projects add {p.root}` brings it back)")
    return 0


def _cmd_rename(a) -> int:
    from agentrykit import rename as RN
    p = _project(a.name)
    did = RN.apply(p.root, a.new)
    print("\n".join(did) if did else f"{p.name} is already called {a.new.strip()}")
    return 0


def _cmd_relink(a) -> int:
    did = relink(a.name, Path(a.path or "."))
    print("\n".join(did) if did else "nothing to relink: this folder's board is where ak looks for it")
    return 0


def _cmd_priority(a) -> int:
    p = R.set_priority(a.name, a.priority)
    print(f"{p.name}: priority {p.priority}")
    return 0


def _ask_handover(p: R.Project, resets_at: str) -> list[str]:
    """A worker chat that stands for over an hour wakes with its whole context at full price. Asked to hand over
    now, its ticket goes on in a fresh chat after the pause. Nothing is stopped; the tickets asked are returned."""
    until = _dt.datetime.fromisoformat(resets_at).astimezone()
    if (until - _dt.datetime.now(_dt.timezone.utc)).total_seconds() < 3600:
        return []
    from agentrykit import board as B, launch as L, watcher as W
    cfg, asked = B.kit_config(p.root), []
    for w in L.parse_panes(L.panes(cfg) or []):
        t = w["ticket"]
        if not W.type_message(w["pane"], f"[ak] {p.name} pauses until {until:%H:%M} (usage window). Woken after that, this "
                              "chat would pay for its whole context again. So stop at the next clean point, commit, run "
                              f'`ak board requeue {t} --note "handover: state, branch, next step"`, then `ak retire`; a fresh '
                              "chat goes on from there after the pause. If a job of yours still runs, let it end and note "
                              "its result first.", cfg=cfg):
            asked.append(t)
    return asked


def _cmd_pause(a) -> int:
    if getattr(a, "until_window", False):
        from agentrykit import capacity as CAP, home_tick as HT
        w = CAP.five_hour(HT.usage_now())
        if w is None or not w.resets_at:
            raise R.RegistryError("the 5-hour window's reset time can't be read now; nothing was paused")
        p = R.pause_for_window(a.name, w.resets_at)
        said = _ask_handover(p, w.resets_at) if p.pause_window else []
        print(f"{p.name}: " + (f"paused until the 5-hour window resets ({p.pause_window[:16].replace('T', ' ')}), then it "
                               "goes on by itself" if p.pause_window else "already paused by somebody; left as it is"))
        if said:
            print("asked for a handover: " + ", ".join(said))
        return 0
    p = R.set_paused(a.name, a.projects_cmd == "pause")
    print(f"{p.name}: {'paused (no worker slots)' if p.paused else 'resumed'}")
    return 0


def _cmd_act(a) -> int:
    from agentrykit import board as B
    from agentrykit import akd
    t = act(a.name, a.verb, a.rest)
    # strict tier: akd signed the write with the launch's name, not main's; show who it really was
    who = (akd._ask({"op": "whoami"}).get("by") or "agent") if akd.agent_side() else main_name()
    sid = t["id"] if akd.agent_side() else B.shown(t["id"], B.key_of(_project(a.name).root))  # no registry there
    print(f"{sid} [{B.SHOWN_STATUS.get(t['status'], t['status'])}] ({who})")
    return 0


def _cmd_say(a) -> int:
    how = say(a.name, a.target, a.message, ask=not (a.fyi or a.reminder), fyi=a.fyi, reminder=a.reminder,
              urgent=a.urgent)
    if how == "typed":
        print("typed into the live chat")
    elif how == "queued":
        print("queued; the chat gets it when it starts")
    else:
        print(f"not typed: {how.split(': ', 1)[1]}. Queued; the chat gets it on a later pass of the machine ticker")
    return 0


def _wrap(fn):
    def run(a) -> int:
        from agentrykit.board import BoardError
        from agentrykit.config import ConfigError
        from agentrykit.rename import RenameError
        try:
            return fn(a)
        except (R.RegistryError, ActError, BoardError, RenameError, ConfigError) as e:
            print(f"ak projects: {e}", file=sys.stderr)
            return 2
    return run


def register(sub) -> None:
    p = sub.add_parser("projects", help="every AgentryKit project on this machine: list, add, remove, rename, priority, pause")
    s = p.add_subparsers(dest="projects_cmd", metavar="<action>")
    q = s.add_parser("list", help="name, priority, ticket counts, workers, last activity")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=_wrap(_cmd_list))
    q = s.add_parser("add", help="register an already-initialised project")
    q.add_argument("path")
    q.add_argument("--priority", choices=R.PRIORITIES, default="normal")
    q.add_argument("--parent", help="file it under this top-level project (key, name or path)")
    q.set_defaults(func=_wrap(_cmd_add))
    q = s.add_parser("set", help="move a project under a top-level project, or back to top level")
    q.add_argument("name", help="name, key or path")
    q.add_argument("--parent", required=True, help="the parent's key, name or path; `none` = top level")
    q.set_defaults(func=_wrap(_cmd_set))
    q = s.add_parser("remove", help="forget a project (its .agentrykit/ and state stay)")
    q.add_argument("name", help="name, key or path")
    q.set_defaults(func=_wrap(_cmd_remove))
    q = s.add_parser("rename", help="rename a project everywhere AgentryKit shows it (folder and repo untouched)")
    q.add_argument("name", help="name, key or path")
    q.add_argument("new", help="the new name")
    q.set_defaults(func=_wrap(_cmd_rename))
    q = s.add_parser("relink", help="after moving or renaming a project's folder: bring its board and state along")
    q.add_argument("name", nargs="?", help="the project as the registry knows it (default: found by its name)")
    q.add_argument("path", nargs="?", help="its new folder (default: here)")
    q.set_defaults(func=_wrap(_cmd_relink))
    q = s.add_parser("priority", help="set first | high | normal | low")
    q.add_argument("name", help="name, key or path")
    q.add_argument("priority", choices=R.PRIORITIES)
    q.set_defaults(func=_wrap(_cmd_priority))
    for verb, hlp in (("pause", "no worker slots, still listed"), ("resume", "undo pause")):
        q = s.add_parser(verb, help=hlp)
        q.add_argument("name", help="name, key or path")
        if verb == "pause":
            q.add_argument("--until-window", action="store_true",
                           help="only until the running 5-hour usage window resets; then the kit resumes it by itself")
        q.set_defaults(func=_wrap(_cmd_pause))
    q = s.add_parser("act", help="main acts on a project's board (add|set|requeue|claim), noted and logged")
    q.add_argument("name", help="name, key or path")
    q.add_argument("area", choices=("board",))
    q.add_argument("verb", choices=ACT_VERBS)
    q.add_argument("rest", nargs=argparse.REMAINDER, help="the `ak board <verb>` arguments")
    q.set_defaults(func=_wrap(_cmd_act))
    q = s.add_parser("say", help="message a project's chat (default: its top chat); queued if that chat is stopped")
    q.add_argument("name", help="name, key or path")
    q.add_argument("target", nargs="?", help="role or ticket (KEY-<n>); default the top role")
    q.add_argument("message")
    q.add_argument("--fyi", action="store_true", help="a note: no number, no answer expected; it does not start a closed project")
    q.add_argument("--reminder", action="store_true", help="a chat's own reminder to itself, from a script it left running; it starts the chat if it is closed")
    q.add_argument("--urgent", action="store_true", help="not typed at once: tried again every few seconds for 30 s, then first in line at the ticker")
    q.set_defaults(func=_wrap(_cmd_say))
    q = s.add_parser("trust", help="show a project's commands waiting for approval; --yes approves them (any chat; logged)")
    q.add_argument("name", help="name, key or path")
    q.add_argument("--yes", "-y", action="store_true", help="approve exactly the commands printed")
    q.add_argument("--reason", help="with --yes: why, kept in the log")
    q.set_defaults(func=_wrap(_cmd_trust))
    p.set_defaults(func=_wrap(_cmd_list), json=False)
