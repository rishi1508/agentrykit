"""`akd`: the owner-side broker agents ask through.

One JSON object per line over a Unix socket (`/var/lib/agentrykit/<owner>/akd.sock`, 0660, group
`ak-agents`). Who is calling comes from the kernel, never from the request or the environment:

- peer uid = the owner (akd's own uid)   -> an owner request;
- peer uid = `ak-agent`                  -> an agent request whose role and ticket come from its **launch
  record**: akd walks the peer's parent pids up to a launch's entry pid, matching (pid, start time), so a
  reused pid is not the launch. A caller with no launch above it (it left its tree with `setsid`, `nohup`, a
  tmux of its own) is an *unknown agent*: it may read, nothing else. Leaving the tree only loses rights;
- anything else (`ak-gate`, other users) -> refused.

A launch record is written by the owner (`launch.create`) before the chat starts; the entry script then
binds it once, from inside the new chat, with `launch.get {id}` (agent uid, unbound, younger than
BIND_WINDOW_SEC). The pid it binds survives the `exec` into claude with the same start time. The id is a
128-bit token, but it travels on the entry's argv; handing it over without argv is the launch ticket's (5).

Board and outbox: `board.read`, `board.write` and `outbox.write` act on the project of the
caller's launch, under WRITE_POLICY below, and every note and outbox line they write is signed with the
launch's name (`by_name`), never a `by` from the request. The agent side's `ak board …` and `ak projects say`
are thin clients of these ops (`agent_side()`, `client_board`, `client_say`).

Merge: `merge.request` lands the launch's ticket (a lead may name another of its project)
with agentrykit/strict_merge.land as the owner: bundle back, owner approval for protected paths, gate as
`ak-gate`, compare-and-swap on main. The gate is long, so it runs in a thread and the reply is a job id the
client polls with `merge.status` (`client_merge`).

Push and deploy: `push.branch` pushes the launch's ticket (a lead may name another) from its
quarantine ref with the owner's git, after reading the effective approvals as the owner (agentrykit/strict_push.py);
`deploy.request` (the lead only) runs `commands.deploy|release` from a checkout of the recorded main, as a job polled
with `merge.status`; `approvals.read` answers the approvals as the owner reads them. Agents hold no credentials.

    ak akd run | start | stop | status | unit
"""
from __future__ import annotations

import fcntl
import json
import os
import plistlib
import pwd
import re
import secrets
import select
import signal
import socket
import socketserver
import struct
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import util

PROTOCOL = 1
MAX_REQUEST = 64 * 1024
MAX_REPLY = 32 * 1024 * 1024     # a whole board can be longer than a request may be
IDLE_SEC = 30.0
BIND_WINDOW_SEC = 120.0
AGENT_USER, GATE_USER, AGENTS_GROUP = "ak-agent", "ak-gate", "ak-agents"
LAUNCHD_LABEL = "dev.agentrykit.akd"
UNIT = "agentrykit-akd.service"

OPS = ("whoami", "launch.get", "launch.create", "launch.attach", "board.read", "board.write", "merge.request", "merge.status",
       "push.branch", "deploy.request", "outbox.write", "approvals.read")
UNKNOWN_AGENT_OPS = frozenset({"whoami", "launch.get", "board.read"})
OWNER_ONLY_OPS = frozenset({"launch.create", "launch.attach"})
LATER: dict[str, int] = {}
JOB_POLL_SEC = 2.0
RESERVED_ROLES = frozenset({"owner", "main", "unknown-agent", "agent", "gate"})

# Write policy, by launch role. Columns: worker (developer, reviewer and every other ticket role), lead (the
# project's top chat: lead or assistant), home (the machine's main chat, across registered projects).
LEAD_ROLES = frozenset({"lead", "assistant"})
HOME_ROLES = frozenset({"home"})
WORKER_STATUSES = frozenset({"blocked", "review", "parked"})
WRITE_VERBS = ("add", "set", "requeue", "claim", "take")
SET_FIELDS = ("title", "scope", "details", "priority", "model", "owner", "role")
MAX_TEXT = 16 * 1024
WRITE_POLICY = {
    #  verb:        (worker,     lead,      home)
    "add":         (True,       True,      True),
    "set:own":     (True,       True,      True),    # note / checkpoint / blocked / review / parked on its ticket
    "set:other":   (False,      True,      True),    # another ticket of the project (home: note/status, logged)
    "set:done":    (False,      True,      False),
    "set:fields":  (False,      True,      False),   # title, scope, priority, owner, role ...
    "merge:own":   (True,       True,      False),   # merge.request for its own ticket (home: `projects act`)
    "merge:other": (False,      True,      False),
    "requeue":     (False,      True,      False),
    "claim":       (False,      True,      False),
    "take":        (False,      True,      False),
}

# Linux; Python names neither (SO_PEERPIDFD needs kernel 6.5+). None = not on this platform.
SO_PEERPIDFD: int | None = getattr(socket, "SO_PEERPIDFD", 77) if sys.platform.startswith("linux") else None
_pidfd_open: Callable[[int], int] | None = getattr(os, "pidfd_open", None)
# macOS <sys/un.h>
SOL_LOCAL, LOCAL_PEERCRED, LOCAL_PEERPID = 0, 1, 2
_XUCRED = struct.Struct("=IIh2x16I")


class AkdDown(OSError):
    """No broker answers on the socket."""


# ---------- the process table

def _parse_stat(text: str) -> tuple[int, str]:
    """(ppid, start time in clock ticks) from /proc/<pid>/stat. The name (field 2) may hold ')' and spaces,
    so split after the last ')'."""
    rest = text[text.rindex(")") + 2:].split()
    return int(rest[1]), rest[19]


def proc_info(pid: int) -> tuple[int, str] | None:
    """(ppid, start time) of a live pid, or None. Linux reads /proc; macOS asks ps."""
    if pid <= 0:
        return None
    if os.path.isdir("/proc/self"):
        try:
            return _parse_stat(Path(f"/proc/{pid}/stat").read_text())
        except (OSError, ValueError, IndexError):
            return None
    try:
        out = subprocess.run(["ps", "-o", "ppid=", "-o", "lstart=", "-p", str(pid)], capture_output=True,
                             text=True, timeout=5).stdout.strip()
        ppid, start = out.split(None, 1)
        return int(ppid), " ".join(start.split())
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


# ---------- who is on the other end

@dataclass
class Peer:
    pid: int
    uid: int
    alive: Callable[[], bool] = field(default=lambda: True, repr=False)
    pidfd: int | None = None

    def close(self) -> None:
        if self.pidfd is not None:
            os.close(self.pidfd)
            self.pidfd = None


def parse_xucred(raw: bytes) -> int:
    """The uid from a macOS `struct xucred` (LOCAL_PEERCRED)."""
    version, uid, *_ = _XUCRED.unpack(raw[:_XUCRED.size])
    if version != 0:
        raise OSError(f"unexpected xucred version {version}")
    return uid


def _pidfd_gone(fd: int) -> bool:
    p = select.poll()
    p.register(fd, select.POLLIN)
    return bool(p.poll(0))


def peer_of(sock: socket.socket) -> Peer:
    """The peer's pid and uid from the kernel. Linux also holds a pidfd (SO_PEERPIDFD, else pidfd_open) so
    `alive()` can tell the process is still the one that connected; without one it compares start times."""
    if sys.platform.startswith("linux"):
        pid, uid, _gid = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                                                             struct.calcsize("3i")))
        fd = None
        if SO_PEERPIDFD is not None:
            try:
                fd = struct.unpack("i", sock.getsockopt(socket.SOL_SOCKET, SO_PEERPIDFD, 4))[0]
            except OSError:
                fd = None
        if fd is None and _pidfd_open is not None:
            try:
                fd = _pidfd_open(pid)
            except OSError:
                fd = None
    elif sys.platform == "darwin":
        uid = parse_xucred(sock.getsockopt(SOL_LOCAL, LOCAL_PEERCRED, _XUCRED.size))
        pid = struct.unpack("i", sock.getsockopt(SOL_LOCAL, LOCAL_PEERPID, 4))[0]
        fd = None
    else:
        raise OSError(f"akd: no peer credentials on {sys.platform}")
    if fd is not None:
        return Peer(pid=pid, uid=uid, alive=lambda: not _pidfd_gone(fd), pidfd=fd)
    first = proc_info(pid)
    return Peer(pid=pid, uid=uid, alive=lambda: first is not None and proc_info(pid) == first)


# ---------- launch records

_ID = re.compile(r"[0-9a-f]{8,64}")
_ROLE = re.compile(r"[a-z][a-z0-9-]{0,31}")
_ENV_KEY = re.compile(r"AGENTRYKIT_[A-Z_]{1,40}")
MAX_ARGV, MAX_ARG = 64, 32 * 1024
DIR_CHECK_SEC = 3600.0


class LaunchStore:
    """One owner-only JSON file per launch: who the chat is, and (once bound) its entry pid + start time."""

    def __init__(self, directory: Path):
        self.dir = Path(directory)
        self.lock = threading.Lock()

    def _file(self, lid: str) -> Path | None:
        return self.dir / f"{lid}.json" if isinstance(lid, str) and _ID.fullmatch(lid) else None

    def _write(self, rec: dict) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.dir, 0o700)
        util.atomic_write(self.dir / f"{rec['id']}.json", json.dumps(rec, indent=1), mode=0o600)

    def create(self, *, role: str, ticket: str, worktree: str = "", number: str = "", project: str = "",
               argv: list[str] | None = None, cwd: str = "", config_dir: str = "",
               env: dict[str, str] | None = None) -> dict:
        rec = {"id": secrets.token_hex(16), "role": role, "ticket": ticket, "worktree": worktree,
               "number": str(number), "project": project, "created": time.time(), "entry_pid": None,
               "entry_start": None, "argv": list(argv or []), "cwd": cwd, "config_dir": config_dir,
               "env": dict(env or {}), "pane_pid": None, "pane_start": None}
        self._write(rec)
        return rec

    def get(self, lid: str) -> dict | None:
        f = self._file(lid)
        try:
            return json.loads(f.read_text()) if f else None
        except (OSError, ValueError):
            return None

    def _all(self):
        for f in self.dir.glob("*.json") if self.dir.is_dir() else ():
            try:
                yield json.loads(f.read_text())
            except (OSError, ValueError):
                continue

    def bound(self) -> dict[tuple[int, str], dict]:
        return {(int(r["entry_pid"]), str(r["entry_start"])): r for r in self._all() if r.get("entry_pid")}

    def waiting(self) -> dict[tuple[int, str], dict]:
        """Launches whose cockpit pane is known and whose entry has not asked yet, by (pane pid, start)."""
        return {(int(r["pane_pid"]), str(r["pane_start"])): r for r in self._all()
                if r.get("pane_pid") and not r.get("entry_pid")}

    def attach(self, lid: str, pane_pid: int, pane_start: str) -> tuple[dict | None, str]:
        with self.lock:
            rec = self.get(lid)
            if rec is None:
                return None, "no such launch"
            if rec.get("pane_pid") or rec.get("entry_pid"):
                return None, "launch already has its pane"
            rec.update(pane_pid=pane_pid, pane_start=pane_start)
            self._write(rec)
            return rec, ""

    def bind(self, lid: str, pid: int, start: str, via_pane: bool = False) -> tuple[dict | None, str]:
        with self.lock:
            rec = self.get(lid)
            if rec is None:
                return None, "no such launch"
            if rec.get("entry_pid"):
                return None, "launch already bound"
            if rec.get("pane_pid") and not via_pane:
                return None, "this launch belongs to a cockpit pane; only a process under it may take it"
            if time.time() - float(rec.get("created") or 0) > BIND_WINDOW_SEC:
                return None, "launch too old to bind"
            rec.update(entry_pid=pid, entry_start=start)
            self._write(rec)
            return rec, ""


class JobStore:
    """Merge jobs: one owner-only JSON file each, so `merge.status` still answers after the client reconnects.
    One running job per (project, ticket): asking again returns the running one."""

    def __init__(self, directory: Path):
        self.dir = Path(directory)
        self.lock = threading.Lock()

    def _write(self, job: dict) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.dir, 0o700)
        util.atomic_write(self.dir / f"{job['id']}.json", json.dumps(job, indent=1), mode=0o600)

    def get(self, jid) -> dict | None:
        if not (isinstance(jid, str) and _ID.fullmatch(jid)):
            return None
        try:
            return json.loads((self.dir / f"{jid}.json").read_text())
        except (OSError, ValueError):
            return None

    def start(self, project: str, ticket: str, by: str) -> tuple[dict, bool]:
        with self.lock:
            for f in self.dir.glob("*.json") if self.dir.is_dir() else ():
                j = self.get(f.stem)
                if j and j["state"] == "running" and (j["project"], j["ticket"]) == (project, ticket):
                    return j, False
            job = {"id": secrets.token_hex(8), "project": project, "ticket": ticket, "by": by, "state": "running",
                   "started": time.time(), "ended": None, "code": None, "message": "", "head": ""}
            self._write(job)
            return job, True

    def finish(self, jid: str, **result) -> None:
        with self.lock:
            job = self.get(jid)
            if job:
                job.update(state="done", ended=time.time(), **result)
                self._write(job)


def default_store() -> LaunchStore:
    from .ownerstate import owner_dir
    return LaunchStore(owner_dir() / "akd" / "launches")


# ---------- the broker

def _uid_of(name: str) -> int | None:
    try:
        return pwd.getpwnam(name).pw_uid
    except KeyError:
        return None


def _iso() -> str:
    from ._ccommon import iso
    return iso()


def web_claims_owner(name) -> bool:
    from .web import claims_owner
    return claims_owner(str(name))


def by_name(rec: dict) -> str:
    """How an agent's lines are signed: from the launch, never from the request."""
    who = " ".join(x for x in (str(rec.get("role") or "agent").capitalize(), str(rec.get("number") or "")) if x)
    return f"{who} · {rec['ticket']}" if rec.get("ticket") else who


def column(role: str) -> int:
    """Which WRITE_POLICY column a launch role reads: 0 worker, 1 lead, 2 home."""
    return 2 if role in HOME_ROLES else 1 if role in LEAD_ROLES else 0


def write_refusal(rec: dict, req: dict, ticket: dict | None) -> str:
    """Why this launch may not make this board write, or "" when it may. `ticket` is the ticket before the
    change (None for add). Hold is not decided here: the board itself refuses to lift it, or to change a held
    ticket's status at all, for anyone but the owner (Board.update, Board._hold_check)."""
    role, verb = str(rec.get("role") or ""), req.get("verb")
    col, name = column(role), f"the {role} chat"
    if verb not in WRITE_VERBS:
        return f"verb must be one of {', '.join(WRITE_VERBS)}"
    if verb != "set":
        return "" if WRITE_POLICY[verb][col] else f"{verb} is not for {name}" + (
            ": set --status review with your evidence, or ask your lead in the ticket" if col == 0 else "")
    own = ticket is not None and ticket.get("id") == rec.get("ticket")
    if not WRITE_POLICY["set:own" if own else "set:other"][col]:
        return f"{name} may change only its own ticket ({rec.get('ticket') or '-'}), not {ticket and ticket['id']}"
    status = req.get("status")
    if status == "done" and not WRITE_POLICY["set:done"][col]:
        return f"done is not for {name}: set --status review with your evidence"
    if status and status != "done" and col == 0 and status not in WORKER_STATUSES:
        return f"{name} may set its ticket to {', '.join(sorted(WORKER_STATUSES))}, not {status}"
    fields = [k for k in SET_FIELDS if (req.get("fields") or {}).get(k) is not None]
    if fields and not WRITE_POLICY["set:fields"][col]:
        return f"{name} may not change {', '.join(fields)}; say what should change in a note"
    return ""


def _reply(ok: bool, **kw) -> bytes:
    return (json.dumps({"ok": ok, **kw}, ensure_ascii=False) + "\n").encode()


def _no(why: str) -> bytes:
    return _reply(False, why=why)


@dataclass
class ProjectRef:
    key: str
    root: Path
    state: Path          # the kit state dir: <state>/board holds the tickets
    top: str             # the project's top role (whose outbox an agent's message goes to)


def resolve_project(text: str) -> ProjectRef:
    """A registered project by key or name (what a launch record holds); RegistryError when unknown."""
    from . import board as B
    from . import registry as R
    from . import roles as RO
    p = R.resolve(text)
    if p.missing:
        raise R.RegistryError(f"{p.name}: {p.root} no longer holds an AgentryKit project")
    cfg = B.kit_config(p.root)
    return ProjectRef(key=p.key, root=p.root, state=B.kit_state_dir(p.root, cfg), top=RO.top_role(cfg))


def _home_dir() -> Path:
    from .projects import home_dir
    return home_dir()


class Broker:
    def __init__(self, *, store: LaunchStore, owner_uid: int, agent_uid: int | None, gate_uid: int | None,
                 proc_info: Callable[[int], tuple[int, str] | None] = proc_info,
                 projects: Callable[[str], ProjectRef] = resolve_project,
                 home: Callable[[], Path] = _home_dir,
                 dir_check: Callable[[str], list] | None = None,
                 merger: Callable[..., object] | None = None, jobs_dir: Path | None = None,
                 pusher: Callable[..., object] | None = None, deployer: Callable[..., object] | None = None):
        self.store, self.owner_uid, self.agent_uid, self.gate_uid = store, owner_uid, agent_uid, gate_uid
        self.merger, self.pusher, self.deployer = merger, pusher, deployer
        self.jobs = JobStore(jobs_dir or Path(store.dir).parent / "jobs")
        self.proc_info, self.projects, self.home = proc_info, projects, home
        self.dir_check = dir_check or self._dir_problems
        self._dir_seen: dict[str, tuple[float, list]] = {}

    def _dir_problems(self, d: str) -> list:
        from . import strict_setup
        return strict_setup.shared_dir_problems(d, self.owner_uid, strict_setup.Host())

    def dir_ok(self, d: str) -> list:
        """The check of a shared config dir, at most once an hour per dir; a failure is logged and blocks new chats."""
        now = time.monotonic()
        hit = self._dir_seen.get(d)
        if hit is None or now - hit[0] > DIR_CHECK_SEC:
            hit = (now, list(self.dir_check(d)))
            self._dir_seen[d] = hit
            for path, problem, fix in hit[1]:
                print(f"akd: Claude config dir {path}: {problem} (fix: {fix})", file=sys.stderr)
        return hit[1]

    @classmethod
    def default(cls) -> "Broker":
        return cls(store=default_store(), owner_uid=os.getuid(), agent_uid=_uid_of(AGENT_USER),
                   gate_uid=_uid_of(GATE_USER))

    def _ancestors(self, pid: int):
        """(pid, start time) from the caller up to init; stops when a process is gone."""
        seen: set[int] = set()
        while pid > 1 and pid not in seen and len(seen) < 256:
            seen.add(pid)
            info = self.proc_info(pid)
            if info is None:
                return
            yield pid, info[1]
            pid = info[0]

    def _launch_of(self, pid: int) -> dict | None:
        bound = self.store.bound()
        for key in self._ancestors(pid):
            if key in bound:
                return bound[key]
        return None

    def _pane_launch_of(self, pid: int) -> dict | None:
        waiting = self.store.waiting()
        for key in self._ancestors(pid):
            if key in waiting:
                return waiting[key]
        return None

    def caller(self, peer: Peer) -> tuple[str, dict | None] | str:
        """("owner"|"agent"|"unknown-agent", launch) or a refusal."""
        if peer.uid == self.owner_uid:
            kind, rec = "owner", None
        elif self.agent_uid is not None and peer.uid == self.agent_uid:
            rec = self._launch_of(peer.pid)
            kind = "agent" if rec else "unknown-agent"
        else:
            return f"uid {peer.uid} is not the owner or {AGENT_USER}"
        if not peer.alive():
            return "caller exited while akd looked it up"
        return kind, rec

    def handle_line(self, peer: Peer, line: bytes) -> bytes:
        try:
            req = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return _no("not a JSON line")
        if not isinstance(req, dict):
            return _no("a request is a JSON object")
        if req.get("v") != PROTOCOL:
            return _no(f"protocol version must be {PROTOCOL}")
        op = req.get("op")
        if op not in OPS:
            return _no(f"unknown op {str(op)[:40]!r}")
        who = self.caller(peer)
        if isinstance(who, str):
            return _no(who)
        kind, rec = who
        if kind == "unknown-agent" and op not in UNKNOWN_AGENT_OPS:
            return _no("unknown agent (no launch above this process): it may read the board, nothing else")
        if op in OWNER_ONLY_OPS and kind != "owner":
            return _no(f"{op} is for the owner only")
        return getattr(self, "op_" + op.replace(".", "_"), self.op_later)(peer, kind, rec, req)

    # ops

    def op_whoami(self, peer, kind, rec, req) -> bytes:
        out = {"kind": kind, "uid": peer.uid, "pid": peer.pid}
        if rec:
            out.update(role=rec["role"], ticket=rec["ticket"], number=rec.get("number"), project=rec.get("project"),
                       launch=rec["id"], by=by_name(rec))
        return _reply(True, **out)

    def op_launch_get(self, peer, kind, rec, req) -> bytes:
        lid = req.get("id")
        if rec and lid in (None, rec["id"]):
            return _reply(True, launch=rec)
        if lid is None and kind == "unknown-agent":
            # the entry in a cockpit pane: its launch is the one whose pane it runs under (no id on argv)
            pane = self._pane_launch_of(peer.pid)
            info = self.proc_info(peer.pid)
            if pane is None or info is None:
                return _no("no launch above this process")
            got, why = self.store.bind(pane["id"], peer.pid, info[1], via_pane=True)
            return _reply(True, bound=True, launch=got) if got else _no(why)
        if lid is None:
            return _no("no launch above this process")
        if kind == "owner":
            got = self.store.get(lid)
            return _reply(True, launch=got) if got else _no("no such launch")
        if kind != "unknown-agent":
            return _no("this process already belongs to a launch")
        info = self.proc_info(peer.pid)
        if info is None:
            return _no("caller exited while akd looked it up")
        got, why = self.store.bind(lid, peer.pid, info[1])
        return _reply(True, bound=True, launch=got) if got else _no(why)

    def op_launch_create(self, peer, kind, rec, req) -> bytes:
        role, ticket = req.get("role"), req.get("ticket")
        if not isinstance(role, str) or not _ROLE.fullmatch(role) or role in RESERVED_ROLES \
                or "owner" in role:     # its lines would claim the owner (by_name)
            return _no("role must be a role name")
        if not isinstance(ticket, str) or len(ticket) > 64:
            return _no("ticket must be a ticket id (empty for a solo role)")
        argv, cwd, cdir, env = req.get("argv"), req.get("cwd", ""), req.get("config_dir", ""), req.get("env") or {}
        if argv is not None and not (isinstance(argv, list) and 0 < len(argv) <= MAX_ARGV and argv[0] == "claude"
                                     and all(isinstance(a, str) and len(a) <= MAX_ARG and "\0" not in a
                                             for a in argv)):
            return _no("argv must be a claude command line")
        for name, v in (("cwd", cwd), ("config_dir", cdir)):
            if not isinstance(v, str) or (v and not v.startswith("/")) or "\0" in v:
                return _no(f"{name} must be an absolute path")
        if not isinstance(env, dict) or not all(isinstance(k, str) and _ENV_KEY.fullmatch(k) and isinstance(v, str)
                                                and len(v) <= 256 for k, v in env.items()):
            return _no("env may carry AGENTRYKIT_* display names only")
        if cdir:
            bad = self.dir_ok(cdir)
            if bad:
                path, problem, fix = bad[0]
                return _no(f"Claude config dir {path}: {problem}; fix: {fix}")
        new = self.store.create(role=role, ticket=ticket, worktree=str(req.get("worktree") or ""),
                                number=str(req.get("number") or ""), project=str(req.get("project") or ""),
                                argv=argv, cwd=cwd, config_dir=cdir, env=env)
        return _reply(True, launch=new)

    # board and outbox

    def _project(self, kind: str, rec: dict | None, req: dict) -> ProjectRef | str:
        """The project an op acts on: the launch's, never another one named in the request, except for the
        home chat (any registered project), and readers without a launch (they only read)."""
        asked = req.get("project")
        if asked is not None and not isinstance(asked, str):
            return "project must be a name"
        mine = str((rec or {}).get("project") or "")
        if kind == "agent" and column(rec["role"]) != 2:
            if not mine:
                return "this launch names no project"
            if asked and asked != mine and self._key(asked) != self._key(mine):
                return f"the {rec['role']} chat works in its own project only, not {asked[:40]!r}"
            asked = mine
        if not asked:
            return "name the project"
        try:
            return self.projects(asked)
        except Exception as e:  # noqa: BLE001 - registry or config errors: say them, never crash the broker
            return str(e)[:200] or "no such project"

    def _key(self, text: str) -> str | None:
        try:
            return self.projects(text).key
        except Exception:  # noqa: BLE001
            return None

    def _board(self, ref: ProjectRef):
        from . import board as B
        return B.Board(ref.state)

    def op_board_read(self, peer, kind, rec, req) -> bytes:
        from . import board as B
        ref = self._project(kind, rec, req)
        if isinstance(ref, str):
            return _no(ref)
        b = self._board(ref)
        try:
            if req.get("ticket"):
                return _reply(True, project=ref.key, ticket=b.get(str(req["ticket"])))
            ts = b.all(include_archive=bool(req.get("all")))
        except B.BoardError as e:
            return _no(str(e))
        if not req.get("all"):
            ts = [t for t in ts if t["status"] != "done"]
        return _reply(True, project=ref.key, tickets=ts)

    def op_board_write(self, peer, kind, rec, req) -> bytes:
        from . import board as B
        if kind != "agent":
            return _no("the owner writes the board directly (`ak board …` in their own terminal), not through akd")
        ref = self._project(kind, rec, req)
        if isinstance(ref, str):
            return _no(ref)
        for k in ("note", "checkpoint", "title", "scope", "details"):
            v = req.get(k) if k in ("note", "checkpoint", "title") else (req.get("fields") or {}).get(k)
            if v is not None and (not isinstance(v, str) or len(v) > MAX_TEXT):
                return _no(f"{k} must be text of at most {MAX_TEXT // 1024} KiB")
        if req.get("fields") is not None and not isinstance(req["fields"], dict):
            return _no("fields must be an object")
        b, verb, by = self._board(ref), req.get("verb"), by_name(rec)
        try:
            before = None if verb == "add" else b.get(str(req.get("ticket") or ""))
            why = write_refusal(rec, req, before)
            if why:
                return _no(why)
            owner = (req.get("fields") or {}).get("owner")
            if owner is not None and web_claims_owner(owner):
                return _no(f"the name {owner!r} is reserved for the owner; a chat names itself")
            if verb == "add":
                t = b.add(str(req.get("role") or ""), str(req.get("title") or ""), str(req.get("scope") or ""),
                          str(req.get("details") or ""), str(req.get("priority") or "P1"),
                          str(req.get("model") or ""), str(req.get("category") or ""),
                          source=str(rec.get("ticket") or ""), status="new", by=by)
            elif verb == "set":
                f = {k: (req.get("fields") or {}).get(k) for k in SET_FIELDS}
                t = b.update(before["id"], status=req.get("status"), note=req.get("note"),
                             checkpoint=req.get("checkpoint"), ask_owner=bool(req.get("ask_owner")), by=by,
                             by_owner=False, **f)
            elif verb == "requeue":
                t = b.requeue(before["id"], str(req.get("note") or ""), by=by, by_owner=False,
                              wait_browser=bool(req.get("wait_browser")))
            elif verb == "claim":
                t = b.claim(before["id"], by, by=by)
            else:
                t = b.take(before["id"], by, by_owner=False)
        except B.BoardError as e:
            return _no(str(e))
        if column(rec["role"]) == 2:
            self._audit(ref, by, f"board-{verb}", req, before, t)
        return _reply(True, project=ref.key, ticket=t, by=by)

    def op_outbox_write(self, peer, kind, rec, req) -> bytes:
        """One line for the project's top chat, signed with the launch's name; the machine ticker types it."""
        from . import util as U
        if kind != "agent":
            return _no("the owner's lines are written and signed by the owner's own commands, not through akd")
        ref = self._project(kind, rec, req)
        if isinstance(ref, str):
            return _no(ref)
        text = req.get("text")
        if not isinstance(text, str) or len(text) > MAX_TEXT:
            return _no(f"text must be text of at most {MAX_TEXT // 1024} KiB")
        from .term import safe_text
        text = " ".join(safe_text(text).split())
        if not text:
            return _no("an empty message")
        to = req.get("to") or ref.top
        if to != ref.top:
            return _no(f"an agent's message goes to the project's top chat ({ref.top}); name the ticket in it")
        by = by_name(rec)
        box = self.home() / "outbox" / ref.key
        box.mkdir(parents=True, exist_ok=True)
        line = {"at": _iso(), "by": by, "text": text, **{k: True for k in ("fyi", "urgent") if req.get(k) is True}}
        with U.file_lock(box / ".lock"):
            with (box / ref.top).open("a") as fh:
                fh.write(json.dumps(line, ensure_ascii=False) + "\n")
        self._audit(ref, by, "say", {"to": ref.top, "text": text}, None, {"delivered": "queued"})
        return _reply(True, project=ref.key, to=ref.top, by=by)

    def _audit(self, ref: ProjectRef, by: str, verb: str, req: dict, before, after) -> None:
        """The project's direct-actions log, as `ak projects act` writes it, in the state dir akd resolved."""
        from .projects import _snap
        from . import util as U
        entry = {"at": _iso(), "by": by, "verb": verb, "via": "akd",
                 "args": {k: v for k, v in req.items() if k not in ("v", "op")},
                 "ticket": (after or {}).get("id", ""), "before": _snap(before),
                 "after": _snap(after) if isinstance(after, dict) and "id" in after else after}
        try:
            f = ref.state / "logs" / "direct-actions.jsonl"
            f.parent.mkdir(parents=True, exist_ok=True)
            with U.file_lock(f.with_suffix(".lock")):
                with f.open("a") as fh:
                    fh.write(json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n")
        except OSError:
            pass

    def op_launch_attach(self, peer, kind, rec, req) -> bytes:
        pane = req.get("pane_pid")
        if not isinstance(pane, int) or isinstance(pane, bool) or pane <= 1:
            return _no("pane_pid must be a pid")
        info = self.proc_info(pane)
        if info is None:
            return _no(f"no process {pane}")
        got, why = self.store.attach(str(req.get("id")), pane, info[1])
        return _reply(True, launch=got) if got else _no(why)

    # merge

    def _merge_ticket(self, kind, rec, req, verb: str = "merge") -> str | tuple[ProjectRef, str]:
        if kind != "agent":
            return f"the owner runs `ak {verb}` in their own terminal, not through akd"
        col = column(rec["role"])
        if col == 2:
            return f"the home chat does not {verb} through akd; it asks the project's lead"
        ref = self._project(kind, rec, req)
        if isinstance(ref, str):
            return ref
        mine, asked = str(rec.get("ticket") or ""), req.get("ticket")
        if asked is not None and not isinstance(asked, str):
            return "ticket must be a ticket id"
        ticket = asked or mine
        if not ticket:
            return "this launch has no ticket; name one"
        if ticket != mine and not WRITE_POLICY["merge:other"][col]:
            return f"the {rec['role']} chat may {verb} its own ticket ({mine or 'none'}), not {ticket[:40]}"
        from .clones import NAME
        if not NAME.fullmatch(ticket):
            return "ticket must be a ticket id"
        return ref, ticket

    def op_merge_request(self, peer, kind, rec, req) -> bytes:
        got = self._merge_ticket(kind, rec, req)
        if isinstance(got, str):
            return _no(got)
        ref, ticket = got
        by = by_name(rec)
        job, fresh = self.jobs.start(ref.key, ticket, by)
        if fresh:
            threading.Thread(target=self._run_merge, args=(ref, ticket, job["id"]), daemon=True,
                             name=f"akd-merge-{ticket}").start()
            self._audit(ref, by, "merge", {"ticket": ticket}, None, {"job": job["id"]})
        return _reply(True, project=ref.key, job=job)

    def _run_merge(self, ref: ProjectRef, ticket: str, jid: str) -> None:
        try:
            if self.merger is None:
                from .strict_merge import land
                res = land(ref.root, ticket, chat=True)
            else:
                res = self.merger(ref.root, ticket, chat=True)
            self.jobs.finish(jid, code=int(res.code), message=str(res.message), head=str(res.head or ""))
        except BaseException as e:  # noqa: BLE001 - a job always ends; the broker keeps serving
            self.jobs.finish(jid, code=3, message=f"akd: the merge stopped: {type(e).__name__}: {e}"[:2000])

    def op_merge_status(self, peer, kind, rec, req) -> bytes:
        if kind != "agent":
            return _no("the owner reads the gate's log and the board directly")
        job = self.jobs.get(req.get("job"))
        if job is None:
            return _no("no such merge job")
        col, mine = column(rec["role"]), str(rec.get("ticket") or "")
        ref = self._project(kind, rec, req)
        if isinstance(ref, str) or job["project"] != ref.key or (job["ticket"] != mine and col != 1):
            return _no("that merge job is not this chat's")
        return _reply(True, job=job)

    # push and deploy

    def op_push_branch(self, peer, kind, rec, req) -> bytes:
        got = self._merge_ticket(kind, rec, req, "push-branch")
        if isinstance(got, str):
            return _no(got)
        ref, ticket = got
        if self.pusher is None:
            from .strict_push import push_branch
            res = push_branch(ref.root, ticket, chat=True)
        else:
            res = self.pusher(ref.root, ticket, chat=True)
        self._audit(ref, by_name(rec), "push.branch", {"ticket": ticket}, None, {"code": int(res.code)})
        return _reply(True, project=ref.key, code=int(res.code), message=str(res.message))

    def op_deploy_request(self, peer, kind, rec, req) -> bytes:
        if kind != "agent" or column(rec["role"]) != 1:
            return _no("only the project's lead asks akd for a deploy or release (the owner runs `ak deploy`)")
        from .strict_push import WHICH
        what = req.get("what")
        if what not in WHICH:
            return _no(f"what must be one of {', '.join(WHICH)}")
        ref = self._project(kind, rec, req)
        if isinstance(ref, str):
            return _no(ref)
        by = by_name(rec)
        job, fresh = self.jobs.start(ref.key, what, by)
        if fresh:
            threading.Thread(target=self._run_deploy, args=(ref, what, job["id"]), daemon=True,
                             name=f"akd-{what}").start()
            self._audit(ref, by, what, {"what": what}, None, {"job": job["id"]})
        return _reply(True, project=ref.key, job=job)

    def _run_deploy(self, ref: ProjectRef, what: str, jid: str) -> None:
        try:
            if self.deployer is None:
                from .strict_push import deploy
                res = deploy(ref.root, what, chat=True)
            else:
                res = self.deployer(ref.root, what, chat=True)
            self.jobs.finish(jid, code=int(res.code), message=str(res.message), head=str(res.head or ""))
        except BaseException as e:  # noqa: BLE001 - a job always ends; the broker keeps serving
            self.jobs.finish(jid, code=3, message=f"akd: the {what} stopped: {type(e).__name__}: {e}"[:2000])

    def op_approvals_read(self, peer, kind, rec, req) -> bytes:
        if kind != "agent":
            return _no("the owner reads approvals with `ak config get approvals`")
        ref = self._project(kind, rec, req)
        if isinstance(ref, str):
            return _no(ref)
        from . import strict_push
        return _reply(True, project=ref.key, approvals=strict_push.approvals(ref.root))

    def op_later(self, peer, kind, rec, req) -> bytes:
        return _no(f"{req['op']} is not built yet (design ticket {LATER.get(req['op'], '?')})")


# ---------- the socket

SOCK_ROOT = Path("/var/lib/agentrykit")


def socket_path() -> Path:
    """The owner's socket. The agent user has no socket of its own: it talks to the one owner's broker on this
    machine (naming a wrong socket gains it nothing: whoever answers there decides by the kernel's uid)."""
    v = os.environ.get("AGENTRYKIT_AKD_SOCK")
    if v:
        return Path(v)
    if agent_side():
        found = sorted(SOCK_ROOT.glob("*/akd.sock"))
        if len(found) == 1:
            return found[0]
    return SOCK_ROOT / pwd.getpwuid(os.getuid()).pw_name / "akd.sock"


class _Handler(socketserver.StreamRequestHandler):
    def setup(self):
        self.request.settimeout(self.server.idle_sec)
        super().setup()

    def handle(self):
        try:
            peer = peer_of(self.request)
        except OSError as e:
            self.wfile.write(_no(f"no peer credentials: {e}"))
            return
        try:
            while True:
                line = self.rfile.readline(MAX_REQUEST + 1)
                if not line:
                    return
                if len(line) > MAX_REQUEST:
                    self._drain(line)
                    self.wfile.write(_no(f"request over {MAX_REQUEST // 1024} KiB"))
                    return
                if line.strip():
                    self.wfile.write(self.server.broker.handle_line(peer, line))
                    self.wfile.flush()
        except (OSError, ValueError):   # idle timeout, reset
            return
        finally:
            peer.close()

    def _drain(self, line: bytes) -> None:
        """Read the rest of an oversize line (bounded) so closing does not reset the reply away."""
        left = 4 * MAX_REQUEST
        while not line.endswith(b"\n") and left > 0:
            line = self.rfile.readline(min(left, MAX_REQUEST))
            if not line:
                return
            left -= len(line)


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = False


def make_server(path: Path, broker: Broker, idle_sec: float = IDLE_SEC) -> Server:
    path = Path(path)
    if not path.parent.exists():
        path.parent.mkdir(parents=True, mode=0o750)
    if path.exists() or path.is_symlink():
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            probe.connect(str(path))
        except OSError:
            path.unlink()               # nobody listens: a stale file from a crash
        else:
            raise OSError(f"akd already listening on {path}")
        finally:
            probe.close()
    old = os.umask(0o117)
    try:
        srv = Server(str(path), _Handler)
    finally:
        os.umask(old)
    os.chmod(path, 0o660)
    try:
        import grp
        os.chown(path, -1, grp.getgrnam(AGENTS_GROUP).gr_gid)
    except (KeyError, PermissionError):
        pass
    srv.broker, srv.idle_sec = broker, idle_sec
    return srv


def request(req: dict, path: Path | None = None, timeout: float = 30.0) -> dict:
    """One request, one reply. Raises AkdDown when nothing listens."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        try:
            s.connect(str(path or socket_path()))
        except (FileNotFoundError, ConnectionRefusedError) as e:
            raise AkdDown(f"akd is not running ({e.strerror})") from e
        s.sendall((json.dumps({"v": PROTOCOL, **req}) + "\n").encode())
        f = s.makefile("rb")
        line = f.readline(MAX_REPLY)
        if not line:
            raise AkdDown("akd closed the connection")
        return json.loads(line)
    finally:
        s.close()


# ---------- the agent side: `ak board …` and `ak projects say` as requests

def agent_side() -> bool:
    """Does this `ak` run as the agent user? Then board and outbox writes are requests to akd: the agent user
    cannot write the board or _home/ itself, and akd signs what it writes with the launch's name."""
    try:
        return pwd.getpwuid(os.getuid()).pw_name == AGENT_USER
    except KeyError:
        return False


def _ask(req: dict) -> dict:
    from .board import BoardError
    try:
        r = request(req)
    except AkdDown as e:
        raise BoardError(f"{e}: the board is reached through akd in strict mode; ask the owner to run `ak akd start`")
    except (OSError, ValueError) as e:
        raise BoardError(f"akd did not answer ({e})")
    if not r.get("ok"):
        raise BoardError(f"akd refused: {r.get('why')}")
    return r


def write_request(verb: str, a, project: str | None = None) -> dict:
    """The board.write request for a parsed `ak board <verb>` (also `ak projects act <project> board <verb>`).
    No `by`: akd names the writer from the launch."""
    req: dict = {"op": "board.write", "verb": verb}
    if project:
        req["project"] = project
    if verb == "add":
        req.update(role=a.role, title=getattr(a, "title", None) or getattr(a, "title_pos", None) or "",
                   scope=a.scope or "", details=a.details or "", priority=a.priority, model=a.model or "",
                   category=a.category or "")
        return req
    req["ticket"] = a.id
    if verb == "set":
        req.update(status=a.status, note=a.note, checkpoint=a.checkpoint, ask_owner=bool(a.ask_owner),
                   fields={k: getattr(a, k, None) for k in SET_FIELDS if getattr(a, k, None) is not None})
    elif verb == "requeue":
        req["note"] = a.note or ""
        req["wait_browser"] = bool(getattr(a, "wait_browser", False))
    return req


def client_board(verb: str, a) -> int:
    """`ak board <verb>` run as the agent user."""
    from . import board as B
    from .term import safe_text
    shown = B.SHOWN_STATUS
    if verb == "list":
        if a.watch:
            raise B.BoardError("--watch is the owner's board pane; list once")
        ts = B._filter(_ask({"op": "board.read", "all": bool(a.all)})["tickets"], a)
        print(json.dumps(ts, indent=1, ensure_ascii=False) if a.json
              else safe_text(B.render_list(ts)) if ts else "No tickets match.")
        return 0
    if verb == "show":
        t = _ask({"op": "board.read", "ticket": a.id})["ticket"]
        print(json.dumps(t, indent=1, ensure_ascii=False) if a.json else safe_text(B.render_ticket(t)))
        return 0
    if verb not in WRITE_VERBS:
        raise B.BoardError(f"`ak board {verb}` is not open to agents in strict mode; ask in your ticket "
                           "(`ak board set <T-n> --note …`)")
    if verb == "add" and not (getattr(a, "title", None) or getattr(a, "title_pos", None)):
        raise B.BoardError('a title is needed: ak add "<what to build>" (or --title)')
    t = _ask(write_request(verb, a))["ticket"]
    print(t["id"] if verb == "add" else f"{t['id']} [{shown.get(t['status'], t['status'])}]")
    return 0


def client_merge(ticket: str | None = None, *, poll: float = JOB_POLL_SEC, sleep=time.sleep, out=None) -> int:
    """`ak merge` run as the agent user: ask akd to land the ticket, then wait for the job. The exit code is
    merge's (0 merged, 1 red, 2 conflict, 3 cannot start, 4 frozen, 6 gate timed out)."""
    from .term import safe_text
    req: dict = {"op": "merge.request"}
    if ticket:
        req["ticket"] = ticket
    job = _ask(req)["job"]
    say = out or (lambda s, err: print(s, file=sys.stderr if err else sys.stdout))
    say(f"ak merge: {job['ticket']} queued with akd (job {job['id']}); the gate runs as {GATE_USER}", True)
    while job["state"] == "running":
        sleep(poll)
        job = _ask({"op": "merge.status", "job": job["id"]})["job"]
    code = job.get("code")
    code = code if isinstance(code, int) and code in (0, 1, 2, 3, 4, 6) else 3
    say(safe_text(str(job.get("message") or "")), code != 0)
    return code


def client_push_branch(ticket: str | None = None) -> int:
    """`ak push-branch` run as the agent user: akd pushes the ticket's quarantine ref as the owner."""
    from .term import safe_text
    req: dict = {"op": "push.branch"}
    if ticket:
        req["ticket"] = ticket
    r = _ask(req)
    code = r.get("code")
    code = code if isinstance(code, int) and 0 <= code <= 4 else 3
    print(safe_text(str(r.get("message") or "")), file=sys.stderr if code else sys.stdout)
    return code


def client_deploy(what: str, *, poll: float = JOB_POLL_SEC, sleep=time.sleep) -> int:
    """`ak deploy` run as the agent user (the lead): akd runs it from the recorded main as the owner."""
    from .term import safe_text
    job = _ask({"op": "deploy.request", "what": what})["job"]
    print(f"ak deploy: {what} queued with akd (job {job['id']})", file=sys.stderr)
    while job["state"] == "running":
        sleep(poll)
        job = _ask({"op": "merge.status", "job": job["id"]})["job"]
    code = job.get("code")
    code = code if isinstance(code, int) and 0 <= code <= 4 else 3
    print(safe_text(str(job.get("message") or "")), file=sys.stderr if code else sys.stdout)
    return code


def client_say(project: str | None, target: str | None, text: str, fyi: bool = False, urgent: bool = False) -> str:
    """`ak projects say` run as the agent user: one line in its project's outbox, for the top chat."""
    req = {"op": "outbox.write", "text": text, **({"fyi": True} if fyi else {}), **({"urgent": True} if urgent else {})}
    if project:
        req["project"] = project
    if target:
        req["to"] = target
    _ask(req)
    return "queued"


# ---------- the service

def _state_dir() -> Path:
    from .ownerstate import owner_dir
    d = owner_dir() / "akd"
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    return d


def _pid_file() -> Path:
    return _state_dir() / "akd.pid"


def running_pid() -> int | None:
    f = _pid_file()
    if not f.exists():
        return None
    fd = os.open(f, os.O_RDONLY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            try:
                return int(f.read_text().strip() or 0) or None
            except ValueError:
                return None
        fcntl.flock(fd, fcntl.LOCK_UN)
        return None
    finally:
        os.close(fd)


def run(path: Path | None = None) -> int:
    """The broker in the foreground (what the unit and `start` run). One per owner: flocked pid file."""
    fd = os.open(_pid_file(), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("akd: already running", file=sys.stderr)
        return 1
    os.ftruncate(fd, 0)
    os.write(fd, str(os.getpid()).encode())
    path = path or socket_path()
    srv = make_server(path, Broker.default())
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=srv.shutdown, daemon=True).start())
    print(f"akd: listening on {path} (owner uid {os.getuid()})", flush=True)
    try:
        srv.serve_forever()
    finally:
        srv.server_close()
        try:
            path.unlink()
        except OSError:
            pass
    return 0


def start(wait_sec: float = 5.0) -> str:
    pid = running_pid()
    if pid:
        return f"akd already running (pid {pid})"
    from . import watcher as W
    env = dict(os.environ, PYTHONPATH=W._kit_path())
    with (_state_dir() / "akd.out").open("a") as fh:
        p = subprocess.Popen([sys.executable, "-m", "agentrykit.akd"], cwd=str(Path.home()), env=env,
                             stdin=subprocess.DEVNULL, stdout=fh, stderr=fh, start_new_session=True)
    end = time.monotonic() + wait_sec
    while time.monotonic() < end:
        if running_pid() == p.pid:
            return f"started akd (pid {p.pid})"
        if p.poll() is not None:
            return f"akd exited at once (see {_state_dir() / 'akd.out'})"
        time.sleep(0.05)
    return f"akd (pid {p.pid}) did not come up within {wait_sec:g}s"


def stop(wait_sec: float = 10.0) -> str:
    pid = running_pid()
    if not pid:
        return "akd not running"
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return "akd not running"
    end = time.monotonic() + wait_sec
    while time.monotonic() < end:
        if not running_pid():
            return f"stopped akd (pid {pid})"
        time.sleep(0.05)
    return f"akd (pid {pid}) did not stop within {wait_sec:g}s"


def status_text() -> str:
    pid = running_pid()
    try:
        r = request({"op": "whoami"}, timeout=5)
        ans = f"answers whoami as {r.get('kind')} uid {r.get('uid')}" if r.get("ok") else f"refuses: {r.get('why')}"
    except (OSError, ValueError) as e:
        ans = f"no answer ({e})"
    return f"akd: {'running (pid %d)' % pid if pid else 'not running'} · {socket_path()} · {ans}"


def health(path: Path | None = None, owner_uid: int | None = None) -> tuple[str, str, str]:
    """The `ak doctor` akd row: (status, detail, fix). The socket is there and the owner's
    own, the process that answers on it runs as the owner (the kernel's peer uid, not its say-so), and it
    answers whoami with the owner's uid as the owner."""
    path = Path(path or socket_path())
    me = os.getuid() if owner_uid is None else owner_uid
    start = "ak akd start"
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return "fail", f"no socket at {path}: akd is not running", start
    except OSError as e:
        return "fail", f"{path}: {e.strerror}", start
    if st.st_uid != me:
        return ("fail", f"{path} is owned by uid {st.st_uid}, not yours ({me}): something else made it",
                f"stop what runs as uid {st.st_uid} there, remove {path}, then {start}")
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(5)
    try:
        try:
            s.connect(str(path))
        except OSError as e:
            return "fail", f"{path}: nothing answers ({e.strerror}), a stale socket", start
        peer = peer_of(s)
        peer.close()
        if peer.uid != me:
            return ("fail", f"the process on {path} (pid {peer.pid}) runs as uid {peer.uid}, not yours ({me})",
                    f"kill pid {peer.pid}, remove {path}, then {start}")
        s.sendall((json.dumps({"v": PROTOCOL, "op": "whoami"}) + "\n").encode())
        r = json.loads(s.makefile("rb").readline(MAX_REPLY) or b"{}")
    except (OSError, ValueError) as e:
        return "fail", f"akd on {path} did not answer whoami ({e})", f"ak akd stop; {start}"
    finally:
        s.close()
    if not r.get("ok") or r.get("kind") != "owner" or r.get("uid") != me:
        return ("fail", f"akd answers whoami as {r.get('kind') or r.get('why')} uid {r.get('uid')}, not the owner "
                f"uid {me}", f"ak akd stop; {start}")
    return "ok", f"answers on {path} as you (uid {me})", ""


def wanted() -> bool:
    """akd runs only in the strict tier; the tier lives in `strict`."""
    try:
        from . import strict
        return strict.tier() == "strict"
    except (ImportError, AttributeError):
        return False


def _kit() -> str:
    return str(Path(__file__).resolve().parent.parent)


def unit_text() -> str:
    return ("[Unit]\nDescription=AgentryKit owner broker (akd)\n\n"
            + util.unit_service(f"{sys.executable} -m agentrykit.akd", {"PYTHONPATH": _kit()})
            + "\n[Install]\nWantedBy=default.target\n")


def plist_text() -> str:
    out = str(Path.home() / "Library" / "Logs" / "agentrykit-akd.log")
    return plistlib.dumps({
        "Label": LAUNCHD_LABEL,
        "ProgramArguments": [sys.executable, "-m", "agentrykit.akd"],
        "EnvironmentVariables": {"PYTHONPATH": _kit(), "PATH": os.environ.get("PATH") or os.defpath},
        "RunAtLoad": True, "KeepAlive": True, "StandardOutPath": out, "StandardErrorPath": out,
    }).decode()


def write_unit() -> tuple[Path, str]:
    if sys.platform == "darwin":
        f = Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(plist_text())
        return f, f"load it with: launchctl bootstrap gui/{os.getuid()} {f}"
    d = util.xdg_config_home() / "systemd" / "user"
    d.mkdir(parents=True, exist_ok=True)
    f = d / UNIT
    f.write_text(unit_text())
    return f, f"start it with: systemctl --user daemon-reload && systemctl --user enable --now {UNIT}"


def _cmd(a) -> int:
    if a.action == "run":
        return run()
    if a.action == "start":
        msg = start()
        print(msg)
        return 0 if running_pid() else 1
    if a.action == "stop":
        msg = stop()
        print(msg)
        return 1 if "did not stop" in msg else 0
    if a.action == "unit":
        f, how = write_unit()
        print(f"wrote {f}\n{how}")
        return 0
    print(status_text())
    return 0


def register(sub) -> None:
    p = sub.add_parser("akd", help="the owner broker agents ask through (strict tier)")
    p.add_argument("action", nargs="?", default="status", choices=("status", "run", "start", "stop", "unit"),
                   help="status (default), run (foreground), start/stop (background), unit (systemd/launchd)")
    p.set_defaults(func=_cmd)


if __name__ == "__main__":
    util.tighten_umask()
    sys.exit(run())
