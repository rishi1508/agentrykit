"""The local web page: every project at a glance plus ONE decision queue for the owner.

    ak home web            # start the page if it is not running; print its link (with the run's key)
    ak home web --open     # ... and open it in the browser
    ak home web --stop     # stop it (by its pid file)
    ak home web --rotate-key   # a new key: every old link stops working (the page runs on)
    ak home web --rotate-sign-key   # a new signing key: older decisions stop counting as yours
    ak home web --lan      # opt in: also reachable from a phone on the same network (prints that link)
    ak home web --local    # back to this computer only

stdlib ThreadingHTTPServer on 127.0.0.1, plus the LAN address alone (own key, 12 h) when the owner opts in; port from
projects.toml [home] web_port (0 = any free one). The key stays the same across restarts until the owner
rotates it, so a bookmarked link keeps working; `ak home` opens the page for a person only when
[home] open_browser = 1 (off by default). The page gets the run's key from the link's #k=..., and every /api/ call must send it
(X-AK-Token); a POST must also come from the page's own Origin, and the Host must be this server, so no
other site open in the same browser can read the queue or approve a ticket.

The owner's secrets live in <state>/agentrykit/_owner/ (0700, files 0600), outside _home/
and every project and worktree: `web.key` (this run's key) and `sign.key` (signs decisions; made once).
_home/web.json holds the port and pid only. The guard denies agents that folder, and `ak home web` shows
the key only to a person (never when an agent's environment runs it). Every decision carries an HMAC
made with sign.key over the ticket, verdict, text and time: an answer a chat writes into a ticket file
itself (or a name like "owner (web)" on a board command) has no valid signature, so the ticket stays in
the owner's queue and `ak board show` says it is not the owner's. This holds as long as the guard keeps
agents out of _owner/: they run as the same Unix user, so file modes alone do not stop them.

Routes: GET / (the page; also /all[/list], /p/<key>[/list], /t/<key>/<T-n>, /needs; /c/<key> the channel; `/?v=2` and `/?classic=1` the old ones), GET /api/overview, GET /api/queue, GET /api/history, GET /api/board/<project>, GET
/api/ticket/<project>/<T-n> (any one ticket), GET /api/list?project=&status=&pri=&role=&mine=&q=&sort=&dir=&limit=
(tickets across a project and its children, or all), GET /api/evidence/<project>/<T-n>/<file> (only that ticket's attachment folder), GET /api/diff/<project>/<T-n>
(git diff <main>...<branch>, read-only, capped), GET /api/channel/<project>?q=&who=&urgent=&limit= (its channel), POST /api/decide {project, ticket, verdict:
approve|reject|reply, text}, POST /api/forget-missing (drops the registry rows whose folder is gone).

The queue is derived, never stored: tickets in blocked or review with needs_owner (`--ask-owner`) and no
signed decision yet, ordered by project priority, ticket priority, blocked before review, oldest first.
A decision writes `decision` + a note on the ticket, a line in logs/direct-actions.jsonl, an
`owner_decision` event, and ONE message in the project's outbox for its top chat (the machine ticker
types it into a running chat or starts a closed one). It also moves the work on: any answer to a blocked
ticket, and a reject of a review, sends the ticket back to its worker (in-progress while that worker's
chat runs, else queued again with owner and claim cleared). Approve never merges here; the top chat merges
under the project's own approval rules.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import secrets
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from agentrykit import procfs
from agentrykit import board as B
from agentrykit import registry as R

BY = "owner (web)"
BY_TERMINAL = "owner (terminal)"     # `ak answer` / `ak review` (answer.py): refused inside a chat
OWNER_BYS = (BY, BY_TERMINAL)
BY_47 = " (47 mode)"                 # a top chat's own decision in 47 mode: "acme's Assistant (47 mode)"
VERDICTS = ("approve", "reject", "reply")
PROJECT_ORDER = {p: i for i, p in enumerate(R.PRIORITIES)}       # first, high, normal, low
DIFF_CAP = 512 * 1024
OVERVIEW_FRESH_SEC = 120          # the ticker's overview.json is used while younger than this
CACHE_SEC = 30                    # a board's tickets are re-read when its folder changes, or this old
HISTORY = 20                      # answers kept for the page's "Recent answers"
MACHINE_NOTES = ("attached ", "asks the owner", "[main] ", "[owner] ", "[47 mode] ", "claimed by ", "requeued", "CHECKPOINT: ",
                 "added (", "taken by ")   # notes the board writes itself, never a question
REF_OK = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._/-]*")
INT_KEYS = ("open", "queued", "in-progress", "blocked", "review", "workers", "outbox", "max_chats")
BOOL_KEYS = ("paused", "missing", "chat", "top_running")
PAGE_V3 = Path(__file__).resolve().parent / "templates" / "web_page_v3.html"      # the page (web v3)
PAGE_CHANNEL = Path(__file__).resolve().parent / "templates" / "web_channel.html"  # /c/<key>: the channel
PAGE = Path(__file__).resolve().parent / "templates" / "web_page_v2.html"         # `/?v=2` until web v3 ticket 3b
PAGE_CLASSIC = Path(__file__).resolve().parent / "templates" / "web_page.html"   # `/?classic=1` until web v2 ticket 3


class WebError(Exception):
    def __init__(self, code: int, msg: str):
        super().__init__(msg)
        self.code = code


# ---------- files ----------

def home_dir() -> Path:
    from agentrykit import projects as PJ
    return PJ.home_dir()


def info_path() -> Path:
    return home_dir() / "web.json"


def read_info() -> dict | None:
    try:
        return json.loads(info_path().read_text())
    except (OSError, json.JSONDecodeError):
        return None


def _alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except (OSError, TypeError):
        return False


# ---------- the owner's secrets (never under _home/ or a project) ----------

def owner_dir() -> Path:
    from agentrykit import util
    return util.xdg_state_home() / util.APP / "_owner"


def is_agent() -> bool:
    """Is this process run by a chat (its own environment, or any process above it) rather than a person?"""
    from agentrykit import owner
    return owner.in_chat()


def key_hidden() -> bool:
    """The page's key is kept from this process: a chat runs it, unless it is the top chat in 47 mode
    (no owner blocker for the top chat there)."""
    from agentrykit import owner
    return is_agent() and owner.owner_only("the web page's key") is not None   # kept: it signs as the owner


def _secret(name: str, *, fresh: bool = False, create: bool = True) -> str:
    """The secret in _owner/<name>; made (0600, folder 0700) when missing or `fresh`."""
    from agentrykit import util
    d = owner_dir()
    f = d / name
    if not fresh:
        try:
            got = f.read_text().strip()
            if got:
                return got
        except OSError:
            pass
        if not create:
            return ""
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    val = secrets.token_urlsafe(32)
    util.atomic_write(f, val + "\n", mode=0o600)
    os.chmod(f, 0o600)
    return val


def owner_key() -> str:
    """The running page's key ("" when none was made)."""
    return _secret("web.key", create=False)


LAN_KEY_HOURS = 12


def lan_key(create: bool = False) -> str:
    """The LAN link's own key (_owner/lan.key: "<key> <expires, epoch s>"); "" once LAN_KEY_HOURS have passed.
    `create` (`ak home web --lan`) makes a new one when there is none or it expired."""
    f = owner_dir() / "lan.key"
    try:
        val, until = f.read_text().split()
        if time.time() < int(until):
            return val
    except (OSError, ValueError):
        pass
    if not create:
        return ""
    from agentrykit import util
    val = secrets.token_urlsafe(32)
    owner_dir().mkdir(parents=True, exist_ok=True)
    util.atomic_write(f, f"{val} {int(time.time()) + LAN_KEY_HOURS * 3600}\n", mode=0o600)
    return val


def _sign(t: dict, d: dict, *, create: bool = True) -> str:
    key = _secret("sign.key", create=create)
    if not key:
        return ""
    msg = json.dumps([t.get("id"), t.get("created"), d.get("verdict"), d.get("text"), d.get("by"), d.get("at"),
                      d.get("head", "")], ensure_ascii=False)
    return hmac.new(key.encode(), msg.encode(), hashlib.sha256).hexdigest()


def is_47_by(by) -> bool:
    """A decision by the top chat in 47 mode (`by_47`), never a name that claims the owner."""
    return isinstance(by, str) and by.endswith(BY_47) and not claims_owner(by)


def by_47() -> str:
    """The real author of a top chat's decision in 47 mode: its own name, marked "(47 mode)"."""
    return f"{B.me()}{BY_47}"


def decision_ok(t: dict) -> bool:
    """Is this ticket's decision really the owner's (signed by this machine's web page), or one the top chat
    made in 47 mode with the owner's leave (signed the same way, its author named)?"""
    d = t.get("decision")
    if not isinstance(d, dict) or not d.get("sig") or not (d.get("by") in OWNER_BYS or is_47_by(d.get("by"))):
        return False
    want = _sign(t, d, create=False)
    return bool(want) and hmac.compare_digest(str(d["sig"]).encode(), want.encode())


def _outbox_msg(key: str, role: str, m: dict) -> str:
    return json.dumps(["outbox", key, role, m.get("at"), m.get("by"), m.get("text")], ensure_ascii=False)


def sign_message(key: str, role: str, m: dict) -> dict:
    """An outbox line written as the owner, signed with the owner's key."""
    k = _secret("sign.key")
    return dict(m, sig=hmac.new(k.encode(), _outbox_msg(key, role, m).encode(), hashlib.sha256).hexdigest())


def claims_owner(by: str) -> bool:
    """Any `by` that names the owner is a claim, in any wording ("the owner (web)", "Sam (owner)"),
    case, width or with invisible characters inside it."""
    t = unicodedata.normalize("NFKC", str(by or ""))
    t = "".join(c for c in t if unicodedata.category(c) not in ("Cf", "Cc", "Mn", "Zs"))
    return "owner" in t.casefold()


def message_ok(key: str, role: str, m: dict) -> bool:
    """May the ticker type this outbox line? A line that claims the owner needs the owner's signature; any
    other line speaks only for the chat it names."""
    if not claims_owner(m.get("by", "")):
        return True
    k = _secret("sign.key", create=False)
    if not k or not m.get("sig"):
        return False
    want = hmac.new(k.encode(), _outbox_msg(key, role, m).encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(str(m["sig"]).encode(), want.encode())


def _is_page(pid: int) -> bool:
    """Is `pid` this kit's web page? A stale web.json whose pid is now some other program's is not."""
    if not _alive(pid):
        return False
    try:
        cmd = procfs.read(pid, "cmdline").split(b"\0")
    except OSError:
        return True        # no /proc here: the pid check is all there is
    return b"agentrykit" in cmd and b"web" in cmd and b"--serve" in cmd


def running() -> dict | None:
    """web.json of a live server, else None."""
    info = read_info()
    return info if info and _is_page(int(info.get("pid") or 0)) else None


def url(info: dict, key: bool = True, lan: bool = False) -> str:
    """The page's link (its LAN address when `lan` and the page is on the LAN); with the key only for a
    person (an agent gets the bare address)."""
    on_lan = bool(lan and info.get("lan"))
    host = info["lan"] if on_lan else "127.0.0.1"
    link = f"http://{host}:{info['port']}/"
    token = (lan_key() if on_lan else owner_key()) if key and not key_hidden() else ""
    return f"{link}#k={token}" if token else link


# ---------- data ----------

def _projects() -> list[R.Project]:
    return [p for p in R.load() if not p.missing]


def _board(p: R.Project) -> B.Board:
    return B.board_for(p.root)


def _asked(t: dict) -> tuple[str, str]:
    """(what the owner is asked, when): the `ask` field, else the last note a person or chat wrote."""
    if t.get("ask"):
        return str(t["ask"]), str(t.get("updated", ""))
    for n in reversed(t.get("notes") or []):
        text = str(n.get("text", ""))
        if not (text.startswith("status ") and " -> " in text) and not text.startswith(MACHINE_NOTES):
            return text, str(n.get("at", ""))
    return "", str(t.get("updated", ""))


def _ask(t: dict) -> str:
    return _asked(t)[0]


def _summary(t: dict) -> str:
    """The ticket's plain description: the first paragraph of its scope (else details), at most 280 chars."""
    text = str(t.get("scope") or t.get("details") or "").strip().split("\n\n", 1)[0].strip()
    return text if len(text) <= 280 else text[:279].rstrip() + "…"


def _outcomes(t: dict, who: str) -> dict:
    """What each answer does, in words a non-coder reads before pressing it."""
    if t["status"] == "review":
        return {"if_approve": "The top chat merges it into main under this project's rules.",
                "if_reject": f"It goes back to {who} with your note on what to change.",
                "if_reply": "Your note goes to the top chat; it stays in review."}
    return {"if_approve": "",
            "if_reject": f"It goes back to {who} to rethink, with your note.",
            "if_reply": f"{who} carries on with your answer."}


def _main_branch(p: R.Project) -> str:
    return str((B.kit_config(p.root).get("project") or {}).get("main_branch") or "main")


def _numstat(p: R.Project, br: str) -> list[dict]:
    """[{file, add, del}] of the branch against main, without the diff text (at most 50 files)."""
    from agentrykit.util import run
    main = _main_branch(p)
    if not br or not REF_OK.fullmatch(main) or not REF_OK.fullmatch(br):
        return []
    r = run(["git", "-C", str(p.root), "diff", "--numstat", "--no-ext-diff", "--end-of-options",
             f"{main}...{br}", "--"], check=False)
    out = []
    for line in (r.stdout if r.returncode == 0 else "").splitlines()[:50]:
        parts = line.split("\t", 2)
        if len(parts) == 3:
            out.append({"file": parts[2], "add": _int(parts[0]) if parts[0] != "-" else 0,
                        "del": _int(parts[1]) if parts[1] != "-" else 0})
    return out


def waiting(t: dict) -> bool:
    """Does this ticket need the owner now? The one rule the terminal uses too (needs.waiting), so the
    page and `ak status`/Home count the same tickets: blocked, or a review that asks the owner, with no
    signed decision."""
    from agentrykit import needs
    return needs.waiting(t)


def _branch(p: R.Project, t: dict) -> str:
    if t.get("branch"):
        return str(t["branch"])
    from agentrykit.util import run
    from agentrykit.worktree import ticket_branch
    br = ticket_branch(t["id"])
    if not REF_OK.fullmatch(br):
        return ""
    from agentrykit.clones import INCOMING
    for ref in (br, INCOMING + t["id"]):     # strict tier: the clone's branch came back into the quarantine ref
        ok = run(["git", "-C", str(p.root), "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], check=False)
        if ok.returncode == 0:
            return ref
    return ""


def _item(p: R.Project, t: dict) -> dict:
    q = urllib.parse.quote
    base = f"/api/evidence/{q(p.key)}/{t['id']}/"
    ev = [{"kind": a.get("kind", ""), "caption": a.get("caption", ""), "file": a.get("file", ""),
           "url": base + q(a["file"])} for a in t.get("attachments") or [] if a.get("file")]
    br = _branch(p, t)
    ask, asked = _asked(t)
    who = str(t.get("owner") or t.get("role") or "the worker")
    return {"project": p.name, "key": p.key, "project_priority": p.priority, "ticket": t["id"],
            "label": B.shown(t["id"], B.key_of(p.root)), "title": t.get("title", ""), "status": t["status"], "priority": t.get("priority") or "P1",
            "role": t.get("role", ""), "owner": t.get("owner", ""), "ask": ask, "evidence": ev,
            "who": who, "asked": asked, "summary": _summary(t), **_outcomes(t, who),
            "branch": br, "diff": f"/api/diff/{q(p.key)}/{t['id']}" if br else "", "files": _numstat(p, br),
            "created": t.get("created", ""), "since": t.get("updated", ""),
            "forged": bool(t.get("decision"))}     # someone wrote an answer that is not the owner's


_CACHE: dict[str, tuple] = {}     # project key -> (stamp, read at, queue items, board counts, tickets)
_FILES: dict[Path, tuple] = {}     # ticket file -> ((mtime, size), ticket): a write re-reads only its own file


def _tickets(b: B.Board) -> list[dict]:
    """The board's open tickets, loading again only the files that changed since the last read."""
    out, files = [], b._files()
    for f in set(_FILES) - set(files):
        if f.parent == b.dir:
            del _FILES[f]                              # archived or gone
    for f in files:
        try:
            st = f.stat()
            sig = (st.st_mtime_ns, st.st_size)
            hit = _FILES.get(f)
            if not hit or hit[0] != sig:
                hit = _FILES[f] = (sig, b._load(f))
        except (OSError, B.BoardError):
            continue                               # as Board.all: one bad file never hides the rest
        out.append(hit[1])
    return sorted(out, key=lambda t: B.id_num(t["id"]))


def _read(p: R.Project) -> tuple:
    """This project's (waiting items, board counts, tickets). Its board is read again only when its folder changed
    (every ticket write renames a file into it) or the copy is CACHE_SEC old."""
    from agentrykit import projects as PJ
    b = _board(p)
    try:
        mtime = b.dir.stat().st_mtime_ns
    except OSError:
        mtime = None
    stamp = (mtime, p.name, p.priority, str(p.root))
    hit = _CACHE.get(p.key)
    now = time.time()
    if hit and mtime is not None and hit[0] == stamp and now - hit[1] < CACHE_SEC:
        return hit[2], hit[3], hit[4]
    tickets = _tickets(b)
    c = {"open": 0, "in-progress": 0, "blocked": 0, "review": 0}      # as projects.board_counts
    workers = set()
    for t in tickets:
        st = t.get("status")
        if st in PJ.OPEN:
            c["open"] += 1
        elif st in c:
            c[st] += 1
        if st == "in-progress" and t.get("owner"):
            workers.add(t["owner"])
    c["workers"] = len(workers)
    c["last"] = max((t.get("updated", "") for t in tickets), default="")
    items = [_item(p, t) for t in tickets if waiting(t)]
    _CACHE[p.key] = (stamp, now, items, c, tickets)
    return items, c, tickets


def queue() -> list[dict]:
    """Every registered project's tickets waiting for the owner, most urgent first."""
    items = []
    for p in _projects():
        items.extend(_read(p)[0])
    pri = {x: i for i, x in enumerate(B.PRIORITIES)}
    items.sort(key=lambda i: (PROJECT_ORDER.get(i["project_priority"], 1), pri.get(i["priority"], 1),
                              0 if i["status"] == "blocked" else 1, i["created"], B.id_num(i["ticket"])))
    return items


def _int(v) -> int:
    if isinstance(v, bool) or not isinstance(v, (int, float, str)):
        return 0
    try:
        return max(0, int(float(v)))
    except (ValueError, OverflowError):
        return 0


def _clean_row(row: dict) -> dict:
    """One project row as plain, typed data: counts are whole numbers, flags are booleans, the rest is
    text or a number. The main chat may write overview.json, so nothing in it is trusted."""
    out = {}
    for k, v in row.items():
        if k in INT_KEYS:
            out[k] = _int(v)
        elif k in BOOL_KEYS:
            out[k] = bool(v)
        elif v is None or isinstance(v, (str, int, float)):
            out[k] = v
        elif isinstance(v, list) and all(isinstance(x, str) for x in v):
            out[k] = v
    for k in ("open", "in-progress", "blocked", "review", "workers"):
        out.setdefault(k, 0)
    for k in ("name", "priority"):
        out[k] = out[k] if isinstance(out.get(k), str) else ""
    return out


def _board_rows() -> list[dict]:
    """The projects table read from the boards (as projects.rows, through the same cache as the queue)."""
    out = []
    for p in R.load():
        row = {"key": p.key, "name": p.name, "root": str(p.root), "priority": p.priority,
               "paused": p.paused, "missing": p.missing}
        if not p.missing:
            row.update(_read(p)[1])
        out.append(row)
    return out


def _parents() -> dict[str, str | None]:
    """key -> its parent's key, None for a top-level project or one whose parent is no longer registered."""
    ps = R.load()
    keys = {p.key for p in ps}
    return {p.key: p.parent if p.parent in keys else None for p in ps}


def overview() -> dict:
    """The ticker's overview.json while it is fresh; else the same table read from the boards now."""
    from agentrykit._ccommon import iso
    f = home_dir() / "overview.json"
    data = None
    try:
        if time.time() - f.stat().st_mtime < OVERVIEW_FRESH_SEC:
            data = json.loads(f.read_text())
    except (OSError, json.JSONDecodeError):
        pass
    if not isinstance(data, dict) or not isinstance(data.get("projects"), list):
        data = {"at": iso(), "source": "boards", "projects": _board_rows()}
    data["projects"] = [_clean_row(r) for r in data["projects"] if isinstance(r, dict)]
    parents = _parents()
    for r in data["projects"]:      # from the registry, never the file; a parent it no longer has = top level
        r["parent"] = parents.get(r.get("key"))
    data["at"] = data["at"] if isinstance(data.get("at"), str) else iso()
    data["decisions"] = len(queue())          # always counted here, never taken from the file
    return data


BOARD_COLUMNS = (("queued", ("new", "triaged")), ("in-progress", ("in-progress",)), ("blocked", ("blocked",)),
                 ("review", ("review",)), ("done", ("done",)))
BOARD_DONE = 10       # the board shows this many finished tickets, newest first


def board(project: str) -> dict:
    """One project's tickets as columns for the page's board; parked tickets are left out."""
    try:
        p = R.resolve(project)
    except R.RegistryError as e:
        raise WebError(404, str(e)) from None
    if p.missing:
        raise WebError(404, f"{p.name} is missing")
    tickets = _read(p)[2]
    tkey = B.key_of(p.root)
    pri = {x: i for i, x in enumerate(B.PRIORITIES)}
    cols = []
    for name, sts in BOARD_COLUMNS:
        ts = [t for t in tickets if t.get("status") in sts]
        total = len(ts)
        if name == "done":
            ts = sorted(ts, key=lambda t: t.get("updated", ""), reverse=True)[:BOARD_DONE]
        else:
            ts.sort(key=lambda t: (pri.get(t.get("priority") or "P1", 1), t.get("created", ""), B.id_num(t["id"])))
        cols.append({"status": name, "total": total, "cards": [
            {"ticket": t["id"], "label": B.shown(t["id"], tkey), "title": t.get("title", ""), "owner": t.get("owner", ""),
             "role": t.get("role", ""), "priority": t.get("priority") or "P1", "created": t.get("created", ""), "updated": t.get("updated", ""),
             "needs_owner": waiting(t)} for t in ts]})
    return {"project": p.name, "key": p.key, "columns": cols}


def _machine(text: str) -> bool:
    """A line the board writes itself (claimed, status moves, attached...), not a person's or chat's words."""
    return (text.startswith("status ") and " -> " in text) or text.startswith(MACHINE_NOTES)


def ticket(project: str, tid: str) -> dict:
    """Any one ticket for the page's ticket view: its fields, notes, evidence, changed files and branch, and
    the question when it waits on the owner (GET /api/ticket/<project>/<T-n>)."""
    p, b, tid = _find(project, tid)
    try:
        t = b.get(tid)
    except B.BoardError:
        raise WebError(404, "no such ticket") from None
    need = waiting(t)
    out = _item(p, t)
    signed = decision_ok(t)
    d = t.get("decision") if signed else None
    notes = [{"at": str(n.get("at", "")), "by": B.who(n) if n.get("by") else "", "text": str(n.get("text", "")),
              "machine": _machine(str(n.get("text", "")))} for n in t.get("notes") or [] if isinstance(n, dict)]
    out.update({"parent": _parents().get(p.key), "needs_owner": need, "scope": str(t.get("scope") or ""),
                "details": str(t.get("details") or ""), "category": str(t.get("category") or ""),
                "notes": notes, "forged": bool(t.get("decision")) and not signed,
                "decision": {k: str(d.get(k, "")) for k in ("verdict", "text", "by", "at")} if d else None})
    if not need:
        out.update({"ask": "", "asked": ""})
    return out


LIST_SORTS = {"id": lambda r: r["n"], "title": lambda r: r["title"].lower(), "project": lambda r: r["project"].lower(),
              "status": lambda r: B.STATUSES.index(r["status"]) if r["status"] in B.STATUSES else 99,
              "priority": lambda r: B.PRIORITIES.index(r["priority"]) if r["priority"] in B.PRIORITIES else 1,
              "role": lambda r: r["role"], "owner": lambda r: r["owner"].lower(),
              "created": lambda r: r["created"], "updated": lambda r: r["updated"]}
LIST_MAX = 200


def _one(qs: dict, name: str) -> str:
    v = qs.get(name) or [""]
    return str(v[-1]).strip()


def _many(qs: dict, name: str, allowed: tuple, aliases: dict | None = None) -> set[str]:
    out = set()
    for v in ",".join(qs.get(name) or []).split(","):
        v = v.strip()
        if not v:
            continue
        if aliases and v in aliases:
            out.update(aliases[v])
        elif v in allowed:
            out.add(v)
        else:
            raise WebError(400, f"{name}: '{v[:40]}' is not one of {', '.join(allowed + tuple(aliases or ()))}")
    return out


def ticket_list(qs: dict) -> dict:
    """Tickets across one project and its children, or every project, filtered and sorted on the server
    (GET /api/list?project=&status=&pri=&role=&mine=&q=&sort=&dir=&limit=). Archived tickets are left out,
    as on the board; `total` counts every match before `limit`."""
    statuses = _many(qs, "status", B.STATUSES, {"queued": B.QUEUED})
    pris = _many(qs, "pri", B.PRIORITIES)
    roles = {r.strip() for r in ",".join(qs.get("role") or []).split(",") if r.strip()}
    mine = _one(qs, "mine").lower() in ("1", "true", "yes")
    text = _one(qs, "q").lower()[:200]
    sort = _one(qs, "sort") or "updated"
    if sort not in LIST_SORTS:
        raise WebError(400, f"sort: one of {', '.join(LIST_SORTS)}")
    direction = _one(qs, "dir") or ("desc" if sort in ("updated", "created") else "asc")
    if direction not in ("asc", "desc"):
        raise WebError(400, "dir: asc or desc")
    raw = _one(qs, "limit")
    try:
        limit = int(raw) if raw else LIST_MAX
    except ValueError:
        raise WebError(400, "limit: a whole number") from None
    if not 1 <= limit <= LIST_MAX:
        raise WebError(400, f"limit: 1 to {LIST_MAX}")
    parents = _parents()
    ps = _projects()
    if _one(qs, "project"):
        try:
            top = R.resolve(_one(qs, "project"))
        except R.RegistryError as e:
            raise WebError(404, str(e)) from None
        ps = [p for p in ps if p.key == top.key or parents.get(p.key) == top.key]
    rows = []
    for p in ps:
        tkey = B.key_of(p.root)
        for t in _read(p)[2]:
            st = t.get("status", "")
            label = B.shown(t["id"], tkey)
            pri = t.get("priority") or "P1"
            if (statuses and st not in statuses) or (pris and pri not in pris) or (roles and t.get("role") not in roles):
                continue
            need = waiting(t)
            if mine and not need:
                continue
            if text and text not in f"{t['id']}\n{label}\n{t.get('title', '')}\n{t.get('scope', '')}".lower():
                continue
            rows.append({"project": p.name, "key": p.key, "parent": parents.get(p.key), "ticket": t["id"],
                         "label": label, "n": B.id_num(t["id"]), "title": str(t.get("title", "")), "status": st, "priority": pri,
                         "role": str(t.get("role", "")), "owner": str(t.get("owner", "")),
                         "created": str(t.get("created", "")), "updated": str(t.get("updated", "")),
                         "needs_owner": need})
    rows.sort(key=lambda r: (r["project"].lower(), r["n"]))             # a stable tie order
    rows.sort(key=LIST_SORTS[sort], reverse=direction == "desc")
    for r in rows:
        del r["n"]
    return {"total": len(rows), "sort": sort, "dir": direction, "limit": limit, "items": rows[:limit]}


def history() -> list[dict]:
    """The owner's last answers, newest first (kept in _owner/, so no chat can add to them)."""
    try:
        lines = (owner_dir() / "history.jsonl").read_text().splitlines()[-HISTORY:]
    except OSError:
        return []
    out = []
    for x in reversed(lines):
        try:
            out.append(json.loads(x))
        except json.JSONDecodeError:
            pass
    return out


def _find(project: str, tid: str) -> tuple[R.Project, B.Board, str]:
    try:
        p = R.resolve(project)
        b = _board(p)
        tid = B.norm_id(tid, b.key)          # ACME-12, T-12 or 12 within that project
    except (R.RegistryError, B.BoardError) as e:
        raise WebError(404, str(e)) from None
    if p.missing:
        raise WebError(404, f"{p.name} is missing")
    return p, b, tid


def channel(project: str, qs: dict) -> dict:
    """One project's channel, newest last (GET /api/channel/<project>?q=&who=&urgent=1&limit=)."""
    from agentrykit import channel as CH
    try:
        p = R.resolve(project)
    except R.RegistryError as e:
        raise WebError(404, str(e)) from None
    if p.missing:
        raise WebError(404, f"{p.name} is missing")
    try:
        limit = max(1, min(1000, int(_one(qs, "limit") or 200)))
    except ValueError:
        raise WebError(400, "bad limit") from None
    rows = CH.read(p.root, who=_one(qs, "who")[:64], q=_one(qs, "q")[:200], urgent=_one(qs, "urgent") == "1",
                   limit=limit)
    keep = ("at", "from", "to", "body", "urgent", "head")
    return {"project": p.key, "name": p.name, "posts": [{k: e.get(k) for k in keep} for e in rows]}


def evidence(project: str, tid: str, name: str) -> Path:
    """The file, only if it is one of that ticket's attachments inside its attachment folder."""
    from agentrykit import attachments as A
    p, b, tid = _find(project, tid)
    try:
        t = b.get(tid)
    except B.BoardError:
        raise WebError(404, "no such ticket") from None
    if name not in {a.get("file") for a in t.get("attachments") or [] if a.get("file")}:
        raise WebError(404, "no such attachment")
    raw = A.folder(b, tid)
    # a symlinked folder or file is never followed, and the folder must sit inside this board
    if raw.is_symlink() or raw.parent.is_symlink() or (raw / name).is_symlink():
        raise WebError(404, "no such attachment")
    d = raw.resolve()
    f = (d / name).resolve()
    if f.parent != d or not d.is_relative_to(b.dir.resolve()) or not f.is_file():
        raise WebError(404, "no such attachment")
    return f


# The only types evidence is served as (by the suffixes attachments.KINDS allows); anything else downloads.
EVIDENCE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
                  ".gif": "image/gif", ".mp4": "video/mp4", ".webm": "video/webm",
                  ".txt": "text/plain", ".log": "text/plain", ".patch": "text/plain"}


def diff(project: str, tid: str) -> str:
    from agentrykit.util import run
    p, b, tid = _find(project, tid)
    try:
        t = b.get(tid)
    except B.BoardError:
        raise WebError(404, "no such ticket") from None
    br = _branch(p, t)
    if not br:
        raise WebError(404, f"{B.shown(tid, b.key)} has no branch")
    main = _main_branch(p)
    if not REF_OK.fullmatch(main) or not REF_OK.fullmatch(br):     # never an option for git
        raise WebError(404, "the branch name is not one git diff can take")
    r = run(["git", "-C", str(p.root), "diff", "--no-color", "--no-ext-diff", "--end-of-options",
             f"{main}...{br}", "--"], check=False)
    if r.returncode != 0:
        raise WebError(404, f"git diff {main}...{br} failed")
    out = r.stdout
    if len(out.encode()) > DIFF_CAP:
        out = out.encode()[:DIFF_CAP].decode(errors="ignore") + f"\n... cut at {DIFF_CAP // 1024} KB; see `git diff {main}...{br}`\n"
    return out


def _head(p: R.Project, t: dict) -> str:
    from agentrykit.util import run
    br = _branch(p, t)
    if not br or not REF_OK.fullmatch(br):
        return ""
    r = run(["git", "-C", str(p.root), "rev-parse", "--verify", "--quiet", f"{br}^{{commit}}"], check=False)
    return r.stdout.strip() if r.returncode == 0 else ""


def _worker_pane(p: R.Project, tid: str) -> str:
    """The pane of the one chat working on this ticket right now, or "" when none runs (or, oddly, several)."""
    from agentrykit import projects as PJ
    from agentrykit import roles as RO
    try:
        cfg = B.kit_config(p.root)
        panes = PJ._live_targets(cfg, RO.top_role(cfg), tid)
    except Exception:  # noqa: BLE001 - no tmux, no session: nobody runs
        return ""
    return panes[0] if len(panes) == 1 else ""


def _wake_worker(p: R.Project, pane: str, t: dict, verdict: str, text: str, by: str = BY) -> str:
    """Type the owner's answer into the ticket's open worker chat: a blocked worker waits for it there.
    "" when typed, else why not."""
    from agentrykit import watcher as W
    what = {"reply": "answered", "approve": "approved", "reject": "rejected"}[verdict]
    who = f"[{by}] {by}" if is_47_by(by) else "[owner] The owner"
    msg = (f"{who} {what} {B.shown(t['id'], B.key_of(p.root))}" + (f": {text}" if text else "")
           + (". Fix it and send it back for review." if verdict == "reject"
              else ". It is on the ticket too. Act on it and carry on; do not ask again."))
    try:
        return W.type_message(pane, msg, cfg=B.kit_config(p.root))
    except Exception as e:  # noqa: BLE001 - no tmux any more: the top chat passes it on
        return str(e) or type(e).__name__


def _tell_top(p: R.Project, text: str, by: str = BY, ticket: str = "") -> None:
    """One message for the project's top chat, in its outbox: the machine ticker types it into the running
    chat, or starts a closed one for it."""
    from agentrykit import _ccommon as K
    from agentrykit import projects as PJ
    from agentrykit import roles as RO
    top = RO.top_role(B.kit_config(p.root))
    box = PJ.home_dir() / "outbox" / p.key
    box.mkdir(parents=True, exist_ok=True)
    with K.file_lock(box / ".lock"):
        with (box / top).open("a") as fh:
            m = sign_message(p.key, top, {"at": K.iso(), "by": by, "text": text})
            if ticket:          # the ticker drops it if the ticket is done by then
                m["ticket"] = ticket
            fh.write(json.dumps(m, ensure_ascii=False) + "\n")


def decide(project: str, tid: str, verdict: str, text: str = "", by: str = BY) -> dict:
    """The owner's answer: a signed decision + note on the ticket, the ticket moved on, an audit line, an
    event, and a message for the project's top chat."""
    from agentrykit import _ccommon as K
    from agentrykit import projects as PJ
    from agentrykit import util
    from agentrykit import owner
    mode47 = is_47_by(by)
    if not (by in OWNER_BYS or mode47) or (by != BY and owner.owner_only("the owner's answer")) or (
            mode47 and not owner.chat_role()):
        raise WebError(403, "only the web page, the owner's own terminal and the top chat in 47 mode write "
                            "the owner's answers")
    if verdict not in VERDICTS:
        raise WebError(400, f"verdict must be one of {', '.join(VERDICTS)}")
    text = (text or "").strip()
    if verdict == "reply" and not text:
        raise WebError(400, "a reply needs text")
    p, b, tid = _find(project, tid)
    live = _worker_pane(p, tid)
    with b.lock():
        try:
            t = b.get(tid)
        except B.BoardError:
            raise WebError(404, "no such ticket") from None
        if not waiting(t):
            raise WebError(409, f"{B.shown(tid, b.key)} is not waiting for the owner (status {t['status']})")
        before = PJ._snap(t)
        ts = B.now()
        d = {"verdict": verdict, "text": text, "by": by, "at": ts, "head": _head(p, t)}
        d["sig"] = _sign(t, d)
        t["decision"] = d
        t["notes"].append(B.make_note(ts, by, ("[47 mode] " if mode47 else "[owner] ") + verdict
                                      + (f": {text}" if text else "")))
        was = t["status"]
        if was == "blocked" or verdict == "reject":      # back to the worker
            new = "in-progress" if live and t.get("owner") else "triaged"
            t["notes"].append(B.make_note(ts, by, f"status {was} -> {new}"))
            t["status"] = new
            if new == "triaged":                          # nobody holds it: the next worker picks it up
                t["owner"], t["claim"] = "", None
            t.pop("hold", None)                           # the owner's answer lifts an imported ticket's hold
        t["updated"] = ts
        b._write(t)
    line = f"decide {tid} {verdict}" + (f": {text}" if text else "")
    PJ._audit(p.root, {"at": K.iso(), "by": by, "verb": "decide", "args": [tid, verdict, text], "ticket": tid,
                       "before": before, "after": PJ._snap(t)})
    K.log_event(p.root, "owner_decision", by=by, verb="decide", args=line, ticket=tid, status=t["status"],
                verdict=verdict)
    woke = ""
    if t["status"] == "in-progress" and live and (was == "blocked" or verdict == "reject"):
        why = _wake_worker(p, live, t, verdict, text, by)
        woke = "typed" if not why else f"not typed ({why})"
        K.log_event(p.root, "owner_answer_to_worker", ticket=tid, pane=live, result=woke)
    if t["status"] == "review":
        nxt = "merge it under this project's approval rules" if verdict == "approve" else "act on the reply"
    elif t["status"] == "in-progress" and woke == "typed":
        nxt = "nothing: it was typed into its worker's open chat, which carries on"
    elif t["status"] == "in-progress":
        nxt = (f"its worker is still open but the answer was {woke or 'not typed'}: pass it on with "
               f"`ak say {B.shown(tid, b.key)} \"…\"`")
    else:
        nxt = "it is queued again; the next worker reads the owner's note on the ticket"
    if not mode47:          # the top chat made this decision itself: no echo back to it
        _tell_top(p, f"Owner's answer on {B.shown(tid, b.key)} ({t.get('title', '')}): {verdict}"
                  + (f": {text}" if text else "") + f". Next: {nxt}.", by=by, ticket=tid)
    hist = owner_dir() / "history.jsonl"
    with K.file_lock(owner_dir() / ".lock"):
        old = hist.read_text().splitlines()[-(HISTORY * 5 - 1):] if hist.is_file() else []
        util.atomic_write(hist, "\n".join(old + [json.dumps(
            {"at": K.iso(), "project": p.name, "ticket": tid, "label": B.shown(tid, b.key), "title": t.get("title", ""), "verdict": verdict,
             "text": text, "status": t["status"], "by": by}, ensure_ascii=False)]) + "\n", mode=0o600)
    return t


# ---------- HTTP ----------

def _safe(obj):
    """Every string the page gets passes term.safe_text: agents write ticket text, and nothing they write
    reaches the owner with escape sequences or control bytes in it."""
    from agentrykit.term import safe_text
    if isinstance(obj, str):
        return safe_text(obj)
    if isinstance(obj, dict):
        return {k: _safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_safe(v) for v in obj]
    return obj


FAVICON = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><rect width="32" height="32" rx="7" fill="#4338ca"/>'
           '<path d="M10 24 16 8l6 16M12.4 18h7.2" fill="none" stroke="#fff" stroke-width="3" stroke-linecap="round" '
           'stroke-linejoin="round"/></svg>')       # the page's tab icon, so a browser's icon request is not a 404


PAGE_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
PAGE_TID = re.compile(r"[Tt]-\d{1,7}")


def page_route(parts: list[str]) -> bool:
    """The page's own paths (History API routes): /, /all[/list], /p/<key>[/list], /t/<key>/<T-n>, /needs.
    Anything else is a 404 from the server, not a blank page."""
    if parts in ([""], ["index.html"], ["all"], ["all", "list"], ["needs"]):
        return True
    if len(parts) in (2, 3) and parts[0] == "p" and PAGE_KEY.fullmatch(parts[1]):
        return len(parts) == 2 or parts[2] == "list"
    if len(parts) == 2 and parts[0] == "c":
        return bool(PAGE_KEY.fullmatch(parts[1]))
    return len(parts) == 3 and parts[0] == "t" and bool(PAGE_KEY.fullmatch(parts[1]) and PAGE_TID.fullmatch(parts[2]))


class Handler(BaseHTTPRequestHandler):
    server_version = "agentrykit"
    token = ""        # set per server (make_server)
    port = 0
    lan = ""          # this machine's LAN address when the owner opted in (`ak home web --lan`)
    timeout = 30      # a client that stops talking does not hold a thread for ever

    def log_message(self, fmt, *args):  # quiet: the page polls every few seconds
        pass

    def _send(self, code: int, body: bytes | str, ctype: str = "application/json", nonce: str = "",
              download: bool = False) -> None:
        raw = body.encode() if isinstance(body, str) else body
        csp = "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
        if nonce:   # the page: only its own script and styles, pictures and video only from this server
            csp += (f"; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; connect-src 'self'"
                    "; img-src 'self' blob:; media-src 'self' blob:")
        self.send_response(code)
        self.send_header("Content-Type", ctype + ("; charset=utf-8" if ctype.startswith(("text/", "application/json")) else ""))
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", csp)
        self.send_header("X-Frame-Options", "DENY")
        if download:
            self.send_header("Content-Disposition", "attachment")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(raw)

    def _json(self, code: int, obj) -> None:
        self._send(code, json.dumps(_safe(obj), ensure_ascii=False))

    def _hosts(self) -> set[str]:
        hosts = {f"127.0.0.1:{self.port}", f"localhost:{self.port}"}
        if self.lan:                     # the one LAN address the owner opted into; any other name is refused
            hosts.add(f"{self.lan}:{self.port}")
        return hosts

    def _check(self, post: bool) -> None:
        host = self.headers.get("Host", "")
        if host not in self._hosts():
            raise WebError(403, "wrong host")
        got = self.headers.get("X-AK-Token", "")
        if self.lan and host == f"{self.lan}:{self.port}":     # off this machine: only the LAN key, while it lasts
            want = lan_key()
            if not want or not got or not hmac.compare_digest(got.encode(), want.encode()):
                raise WebError(403, "the LAN link expired or is wrong (run `ak home web --lan` for a new one)")
        elif not got or not hmac.compare_digest(got.encode(), self.token.encode()):   # bytes: a non-ASCII header is a 403, not a crash
            raise WebError(403, "missing or wrong token (open the link `ak home web` prints)")
        if post and self.headers.get("Origin", "") not in {f"http://{h}" for h in self._hosts()}:
            raise WebError(403, "wrong Origin")

    def _route(self, post: bool) -> None:
        parts = [urllib.parse.unquote(x) for x in urllib.parse.urlsplit(self.path).path.split("/")[1:]]
        if not post and page_route(parts):
            if self.headers.get("Host", "") not in self._hosts():
                raise WebError(403, "wrong host")
            nonce = secrets.token_urlsafe(18)
            query = urllib.parse.urlsplit(self.path).query.split("&")
            old = parts in ([""], ["index.html"])          # the old pages stay reachable from / until 3b
            page = PAGE_CLASSIC if old and "classic=1" in query else PAGE if old and "v=2" in query else PAGE_V3
            if parts[0] == "c":
                page = PAGE_CHANNEL
            return self._send(200, page.read_text().replace("__NONCE__", nonce), "text/html", nonce)
        if not post and parts == ["favicon.svg"]:
            return self._send(200, FAVICON, "image/svg+xml")
        if not parts or parts[0] != "api":
            raise WebError(404, "not found")
        self._check(post)
        route = parts[1:]
        if post:
            if route == ["forget-missing"]:
                gone = R.forget_missing()
                return self._json(200, {"ok": True, "removed": len(gone)})
            if route != ["decide"]:
                raise WebError(404, "not found")
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = -1
            if n < 0:
                raise WebError(400, "bad Content-Length")
            if n > 64 * 1024:
                raise WebError(413, "too large")
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
            except json.JSONDecodeError:
                raise WebError(400, "bad JSON") from None
            if not isinstance(body, dict):
                raise WebError(400, "bad JSON")
            t = decide(str(body.get("project", "")), str(body.get("ticket", "")), str(body.get("verdict", "")),
                       str(body.get("text") or ""))
            return self._json(200, {"ok": True, "ticket": t["id"], "status": t["status"], "decision": t["decision"]})
        if route == ["overview"]:
            return self._json(200, overview())
        if route == ["queue"]:
            return self._json(200, queue())
        if route == ["history"]:
            return self._json(200, history())
        if len(route) == 2 and route[0] == "board":
            return self._json(200, board(route[1]))
        if len(route) == 3 and route[0] == "ticket":
            return self._json(200, ticket(route[1], route[2]))
        if route == ["list"]:
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query, max_num_fields=50)
            return self._json(200, ticket_list(qs))
        if len(route) == 4 and route[0] == "evidence":
            f = evidence(route[1], route[2], route[3])
            ctype = EVIDENCE_TYPES.get(f.suffix.lower(), "application/octet-stream")
            return self._send(200, f.read_bytes(), ctype, download=ctype == "application/octet-stream")
        if len(route) == 2 and route[0] == "channel":
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query, max_num_fields=10)
            return self._json(200, channel(route[1], qs))
        if len(route) == 3 and route[0] == "diff":
            return self._send(200, diff(route[1], route[2]), "text/plain")
        raise WebError(404, "not found")

    def _do(self, post: bool) -> None:
        try:
            self._route(post)
        except WebError as e:
            self._json(e.code, {"error": str(e)})
        except Exception:  # noqa: BLE001 - one bad request never takes the page down
            import traceback
            traceback.print_exc()          # to logs/web.log; the browser is told nothing about the inside
            self._json(500, {"error": "the page hit an error; see the web log (ak home web)"})

    def do_GET(self):  # noqa: N802
        self._do(False)

    def do_HEAD(self):  # noqa: N802
        self._do(False)

    def do_POST(self):  # noqa: N802
        self._do(True)


def lan_ip() -> str:
    """This machine's address on its local network ("" when it has none). Connecting a UDP socket sends
    nothing; it only asks the OS which address it would use."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            ip = s.getsockname()[0]
    except OSError:
        return ""
    return "" if ip.startswith("127.") or ip == "0.0.0.0" else ip


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self) -> None:
        """Without http.server's reverse name lookup of the address: on a Mac it can take longer than the start may."""
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def make_server(port: int = 0, token: str | None = None, lan_host: str = "") -> ThreadingHTTPServer:
    """A server (not started) on 127.0.0.1; its handler carries the key (the same one across restarts until
    rotated), the real port and the LAN host the owner opted into (`lan_server` listens there)."""
    srv = _Server(("127.0.0.1", port), Handler)
    handler = type("RunHandler", (Handler,), {"token": token or _secret("web.key"),
                                              "port": srv.server_address[1], "lan": lan_host})
    srv.RequestHandlerClass = handler
    return srv


def lan_server(srv: ThreadingHTTPServer) -> ThreadingHTTPServer:
    """The same page on the LAN address only, same port (never 0.0.0.0)."""
    h = srv.RequestHandlerClass
    return _Server((h.lan, h.port), h)


def serve(port: int | None = None, lan: bool = False) -> None:
    """Run in the foreground until stopped; writes web.json (0600: port and pid, never the key) and removes
    it on the way out. The run's key goes to _owner/web.key."""
    from agentrykit import util
    if port is None:
        port = int(R.home().get("web_port") or 0)
    lan_host = lan_ip() if lan else ""
    if lan and not lan_host:
        raise WebError(500, "this computer has no address on a local network")
    last = home_dir() / "web.last-port"          # a bookmarked link keeps its port too
    srv = None
    if not port:
        try:
            srv = make_server(int(last.read_text()), lan_host=lan_host)
        except (OSError, ValueError, OverflowError):
            srv = None
    srv = srv or make_server(port, lan_host=lan_host)
    h = srv.RequestHandlerClass
    info = {"port": h.port, "pid": os.getpid(), "started": B.now(), "lan": lan_host}
    util.atomic_write(info_path(), json.dumps(info) + "\n", mode=0o600)
    util.atomic_write(last, f"{h.port}\n")
    os.chmod(info_path(), 0o600)
    lsrv = lan_server(srv) if lan_host else None
    if lsrv:
        threading.Thread(target=lsrv.serve_forever, daemon=True).start()
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
        if lsrv:
            lsrv.server_close()
        if (read_info() or {}).get("pid") == os.getpid():
            info_path().unlink(missing_ok=True)


def start(wait: float = 5.0, lan: bool | None = None) -> dict:
    """The live server's web.json, starting one in the background first if none runs. `lan` True/False
    restarts a running page that is on the other side of that choice; None takes it as it is."""
    from agentrykit import util
    home_dir().mkdir(parents=True, exist_ok=True)
    with util.file_lock(home_dir() / "web.start.lock"):     # two `ak home web` at once start one page
        return _start(wait, lan)


def _start(wait: float, lan: bool | None) -> dict:
    info = running()
    if info and (lan is None or bool(info.get("lan")) == lan):
        return info
    if info:
        halt()
    log = home_dir() / "logs" / "web.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    argv = [sys.executable, "-m", "agentrykit", "home", "web", "--serve"] + (["--lan"] if lan else [])
    with log.open("a") as fh:
        proc = subprocess.Popen(argv, stdout=fh,
                                stderr=fh, stdin=subprocess.DEVNULL, start_new_session=True)
    end = time.time() + wait
    while time.time() < end:
        info = read_info()
        if info and info.get("pid") == proc.pid:
            return info
        if proc.poll() is not None:
            break
        time.sleep(0.05)
    raise WebError(500, f"the web page did not start; see {log}")


def halt() -> bool:
    """Stop the running server by its pid file; False when none ran."""
    info = running()
    if not info:
        return False
    os.kill(int(info["pid"]), signal.SIGTERM)
    for _ in range(50):
        if not _alive(int(info["pid"])):
            break
        time.sleep(0.05)
    return True


# ---------- Home hooks (home.py calls these on `ak home` / `ak home down`) ----------

def ensure_running() -> str:
    """Start the page if it is not running (idempotent); one status line."""
    was = running()
    try:
        info = start()
    except (WebError, R.RegistryError, OSError) as e:
        return f"web page did not start: {e}"
    # this line lands in a tmux pane a chat could read: the address only, never the key
    return f"web page {'running' if was else 'started'}: {url(info, key=False)} (open it with `ak home web --open`)"


def stop() -> str:
    return "stopped the web page" if halt() else ""


def rotate() -> dict | None:
    """A new key: every link handed out so far stops working. A running page restarts with it (same LAN
    choice); returns its web.json, or None when no page runs."""
    _secret("web.key", fresh=True)
    (owner_dir() / "lan.key").unlink(missing_ok=True)     # the LAN link is cut too
    info = running()
    if not info:
        return None
    lan = bool(info.get("lan"))
    halt()
    return start(lan=lan)


def rotate_sign_key() -> None:
    """A new key for signing decisions: answers signed with the old one stop counting as the owner's (a
    chat that learned the old key could forge them). Outbox messages made before it are refused too."""
    _secret("sign.key", fresh=True)


def open_page() -> str:
    """Open the running page, key included, in a person's browser; "" when it is not a
    person at the keyboard (an agent, or no terminal: a script, cron, systemd), the owner turned it off
    ([home] open_browser, off by default: `ak home web --open` opens it), or no page runs."""
    if is_agent() or not sys.stdin.isatty() or os.environ.get("AGENTRYKIT_NO_BROWSER") or not R.home_value("open_browser"):
        return ""
    info = running()
    if not info:
        return ""
    import webbrowser
    try:
        ok = webbrowser.open(url(info))
    except Exception:  # noqa: BLE001 - no browser here: the line Home printed still has the command
        ok = False
    return "opened the web page in your browser" if ok else ""


# ---------- CLI ----------

def _cmd_web(a) -> int:
    try:
        if a.serve:
            serve(a.port, lan=a.lan)
            return 0
        if a.stop:
            print("stopped the web page" if halt() else "the web page was not running")
            return 0
        from agentrykit import owner
        why = (a.rotate_key or a.rotate_sign_key or a.lan or a.local) and owner.owner_only(
            "ak home web --rotate-key/--rotate-sign-key/--lan/--local")
        if why:
            print(f"ak home web: only the owner rotates the key or opens the page to the network: {why}",
                  file=sys.stderr)
            return 2
        if a.rotate_sign_key:
            rotate_sign_key()
            print("new signing key: decisions signed before now no longer count as yours; answer those again "
                  "from the page", file=sys.stderr)
            if not a.rotate_key:
                return 0
        if a.rotate_key:
            info = rotate() or start()
        else:
            info = start(lan=True if a.lan else (False if a.local else None))
            if a.lan:
                lan_key(create=True)
    except (WebError, R.RegistryError, OSError) as e:
        print(f"ak home web: {e}", file=sys.stderr)
        return 2
    if key_hidden():    # a chat ran this: it gets the address, never the key
        print(url(info, key=False))
        print("ak home web: only the owner sees the page's key; run `ak home web` in your own terminal",
              file=sys.stderr)
        return 2 if a.open else 0
    link = url(info)
    print(link)
    if info.get("lan"):
        print(url(info, lan=True))
        print(f"On the LAN at {info['lan']}: open the second link on a phone on the same Wi-Fi. Anyone on this "
              "network who gets the link can answer for you, and it is plain http (not encrypted): use it only on a "
              f"network you trust. The LAN link works for {LAN_KEY_HOURS} hours; `ak home web --lan` makes a new one. "
              "`ak home web --rotate-key` cuts every old link; `ak home web --local` goes back to this "
              "computer only.")
    if a.rotate_key:
        print("new key: links handed out before stop working", file=sys.stderr)
    if a.open:
        import webbrowser
        webbrowser.open(link)
    return 0


def register_home(hs) -> None:
    """Add `web` to the `ak home` verbs (home.py calls this with its subparsers); once only."""
    if "web" in hs.choices:
        return
    q = hs.add_parser("web", help="the local web page: overview + the owner's decision queue; prints its link")
    q.add_argument("--open", action="store_true", help="also open it in the browser")
    q.add_argument("--stop", action="store_true", help="stop the running page")
    q.add_argument("--rotate-key", action="store_true", help="make a new key: every old link stops working")
    q.add_argument("--rotate-sign-key", action="store_true",
                   help="make a new key for signing decisions: older answers stop counting as yours")
    g = q.add_mutually_exclusive_group()
    g.add_argument("--lan", action="store_true", help="also reachable from a phone on the same network (opt in)")
    g.add_argument("--local", action="store_true", help="this computer only (the default)")
    q.add_argument("--serve", action="store_true", help=argparse.SUPPRESS)
    q.add_argument("--port", type=int, help=argparse.SUPPRESS)
    q.set_defaults(func=_cmd_web)

