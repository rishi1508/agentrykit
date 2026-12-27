"""The board: one JSON file per ticket under the project state dir.

    ak board add --role developer --title "Add /health" --scope "GET /health returns 200"
    ak board list [--status review] [--role developer] [--all] [--json] [--watch 5]
    ak board show T-3 [--json]
    ak board set T-3 [--status review] [--note "..."] [--checkpoint "..."] [--priority P0] ...
    ak board set T-3 --status review --ask-owner      # the owner decides it (web decision queue, web.py)
    ak board requeue T-3 --note "handover: ..."
    ak board claim T-3 --owner "acme-app Developer · T-3"
    ak take T-3 | ak release T-3               # a person takes a ticket over (dispatch leaves it alone) / gives it back
    ak board next --role developer [--claim --owner NAME]
    ak board attach T-3 shot.png [--caption "..."] | --diff <branch>   # evidence (attachments.py)
    ak board archive            # move tickets done > 3 days ago into archive/

Layout: <state>/board/T-<n>.json, <state>/board/next (id counter), <state>/board/.lock (fcntl),
<state>/board/archive/. Notes are append-only. A checkpoint is the latest "where I am" line a
restarted worker reads first (CRITIQUE 5), and it is also kept as a note.

Owner decisions: `needs_owner = true` puts a review ticket in the owner's queue
(a blocked one too, once the top chat passes it up); `decision = {verdict, text, by, at}` takes it out. Entering blocked
or review again clears an old decision, so a new ask reaches the owner again.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as _dt
import fcntl
import functools
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

STATUSES = ("new", "triaged", "in-progress", "review", "blocked", "parked", "done")
QUEUED = ("new", "triaged")
HOLD_LIFTS = QUEUED + ("in-progress",)   # moves that start work on a ticket
PARK_NOTE = re.compile(r"\s*parked\s*\(\s*waiting\s+on\b", re.I)   # a requeue note that means "hold it"
SUMMARY_KEYS = ("id", "title", "role", "status", "priority", "owner")   # what `ak list` shows (Board.summaries)


def owner_session() -> bool:
    """Is this command the owner's own (a real terminal, not inside a chat)? The one place the board asks;
    the owner verbs of the same review replace this body with their shared check."""
    from agentrykit import answer
    return not answer.is_agent() and sys.stdin.isatty()

# what a person reads: "new" and "triaged" both mean waiting for a chat, so both say "queued", as the board pane
# and `ak status` do. Stored values, --status filters and JSON keep the real status.
SHOWN_STATUS = {"new": "queued", "triaged": "queued"}
PRIORITIES = ("P0", "P1", "P2")
ARCHIVE_AFTER_DAYS = 3

# ---------------------------------------------------------------- config (one place)
# Keys B reads that may not be in A's schema yet get these defaults.
B_DEFAULTS: dict = {
    "limits": {"throughput_cap": True, "gate_merges_per_hour": 0},
}
GATED_BY_DEFAULT = ("developer",)


def _merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in over.items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


_ROOTS: dict[str, Path] = {}      # folder -> its main checkout: a board asks once per row


def project_root(start: Path | None = None) -> Path:
    """The main checkout (not a worktree), so every worktree shares one board."""
    env = os.environ.get("AGENTRYKIT_ROOT")
    if env:
        return Path(env).resolve()
    cwd = Path(start or Path.cwd())
    if (known := _ROOTS.get(str(cwd.absolute()))) and (known / ".git").exists():
        return known
    try:
        common = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=cwd,
                                capture_output=True, text=True, check=True).stdout.strip()
        root = _ROOTS[str(cwd.absolute())] = Path(common).resolve().parent
        return root
    except (subprocess.CalledProcessError, FileNotFoundError):
        return cwd.resolve()


def normalise(data: dict, roles: dict | None = None) -> dict:
    """A plain dict with every role resolved (model/effort filled) and B's own defaults."""
    cfg = _merge(B_DEFAULTS, data)
    roles = roles if roles is not None else cfg.get("roles", {})
    out = {}
    for name, r in roles.items():
        r = dict(r)
        r.setdefault("model", "")
        r["model"] = r["model"] or cfg.get("models", {}).get("default") or "opus"
        r["effort"] = r.get("effort") or cfg.get("models", {}).get("effort") or "medium"
        r.setdefault("gated", name in GATED_BY_DEFAULT)
        out[name] = r
    cfg["roles"] = out
    return cfg


def kit_config(root: Path | None = None) -> dict:
    """The project config as a plain dict, through agentrykit.config (module A)."""
    from agentrykit import config as C
    root = root or project_root()
    c = C.load(root, required=False)
    cfg = normalise(c.data, c.roles())
    if not cfg.get("project", {}).get("name"):
        cfg.setdefault("project", {})["name"] = root.name
    cfg["project"]["root"] = str(root)     # launch.session_name keys the tmux session by folder, not by name
    return cfg


def kit_state_dir(root: Path | None = None, cfg: dict | None = None) -> Path:
    """Folder-based (util.state_dir), like events and the registry, so a rename never moves the board.
    A board that older versions keyed by project.name is still found here until `rename` moves it."""
    from agentrykit import util
    root = root or project_root()
    d = util.state_dir(root)
    if util.state_override(root) or (d / "board").is_dir():
        return d
    legacy = legacy_state_dir(root, cfg)
    return legacy if legacy and (legacy / "board").is_dir() else d


def board_for(root: Path | None = None, cfg: dict | None = None) -> "Board":
    """The board of the project at `root` (default this one), labelled with that project's ticket key."""
    root = Path(root) if root else project_root()
    return Board(kit_state_dir(root, cfg), key=ticket_key(cfg) if cfg else key_of(root))


def legacy_state_dir(root: Path, cfg: dict | None = None) -> Path | None:
    """Where older versions kept this project's state when project.name differs from the folder."""
    from agentrykit import util
    name = (cfg or {}).get("project", {}).get("name") if cfg else None
    if name is None:
        try:
            name = kit_config(root)["project"]["name"]
        except Exception:  # a broken config must not hide the board
            return None
    d = util.state_dir(root, name, create=False)
    return None if d == util.state_dir(root, create=False) else d


@functools.lru_cache(maxsize=32)
def _git_user(cwd: str) -> str:
    try:
        return subprocess.run(["git", "config", "user.name"], cwd=cwd, capture_output=True, text=True,
                              timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def human() -> str:
    """The person on whose machine (and behalf) this runs: git user.name (the name teammates know), else the login."""
    cwd = os.environ.get("AGENTRYKIT_ROOT") or os.getcwd()
    return (_git_user(cwd) if os.path.isdir(cwd) else "") or os.environ.get("USER") or "human"


def me() -> str:
    """Who is writing: a chat's own name, else the human (`human()`)."""
    name = os.environ.get("AGENTRYKIT_NAME") or ""
    if name.strip().lower().startswith("owner"):     # the owner's answers come only from the web page (web.py)
        raise BoardError(f"the name {name.strip()!r} is reserved for the owner's own answers; use your chat's name")
    return name or human()


def make_note(ts: str, by: str, text: str) -> dict:
    """A ticket note. When a chat or a tool writes it (by is not the human), `for` names the human it works
    for, so a board shared by a team says whose dev-1 or whose dispatch did what."""
    n = {"at": ts, "by": by, "text": clean_text(text)}
    who = human()
    if by != who:
        n["for"] = who
    return n


def who(n: dict) -> str:
    """'dev-1 (Asha)' for a note written on Asha's behalf; old notes without `for` show just their name."""
    return f"{n['by']} ({n['for']})" if n.get("for") else n["by"]


def _boot_id() -> str:
    from agentrykit.util import boot_id
    return boot_id()


def now() -> str:
    return _dt.datetime.now().astimezone().isoformat(timespec="seconds")


def parse_time(s: str) -> _dt.datetime:
    t = _dt.datetime.fromisoformat(s)
    return t if t.tzinfo else t.astimezone()


# a park can carry a machine-checkable wake condition; dispatch requeues the ticket once it is met.
# A free-text park ("un-park when the rig finishes") is read by nobody, so it never wakes (seen twice).
# So a park names what it waits for; only a person's answer is not seen by itself.
PARK_NEEDS = ("say what it waits for: --until-ticket ID (done), --until-time WHEN, --until-file PATH, or "
              "--waits-for PERSON with --note what they have to say. The first three put it back in the queue by themselves "
              "and tell the top chat")


def parse_until_time(s: str, at: _dt.datetime | None = None) -> str:
    """--until-time: an ISO time, HH:MM (the next one) or +N[m|h|d]. Returns an ISO time with its zone."""
    at = at or _dt.datetime.now().astimezone()
    s = (s or "").strip()
    m = re.fullmatch(r"\+(\d+)([mhd])", s)
    if m:
        n = int(m.group(1))
        unit = {"m": "minutes", "h": "hours", "d": "days"}[m.group(2)]
        return (at + _dt.timedelta(**{unit: n})).isoformat(timespec="seconds")
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", s)
    if m and int(m.group(1)) < 24 and int(m.group(2)) < 60:
        t = at.replace(hour=int(m.group(1)), minute=int(m.group(2)), second=0, microsecond=0)
        return (t if t > at else t + _dt.timedelta(days=1)).isoformat(timespec="seconds")
    try:
        return parse_time(s).isoformat(timespec="seconds")
    except ValueError:
        raise BoardError(f"--until-time {s!r}: give an ISO time, HH:MM or +N[m|h|d]") from None


def ticket_done(ref: str, b: Board) -> bool:
    """Whether the ticket `ref` (ACME-12, or 12 for this board's own) is done; another project's key is looked up."""
    key = ref.rpartition("-")[0].upper()
    if key in ("", "T", b.key.upper()):
        return b.get(f"T-{ref.rpartition('-')[2]}")["status"] == "done"
    from agentrykit import registry
    for p in registry.load():
        if not p.missing and key_of(p.root).upper() == key:
            return board_for(p.root).get(f"T-{ref.rpartition('-')[2]}")["status"] == "done"
    raise BoardError(f"{ref}: no project has the ticket key {key}")


def park_wake(a, b: Board, tid: str = "") -> dict:
    """What the --until-… and --waits-for arguments of a park say."""
    wake = {}
    if a.until_file:
        wake["file"] = str(Path(a.until_file).expanduser().resolve())
    if a.until_time:
        wake["time"] = parse_until_time(a.until_time)
    for ref in re.split(r"[,\s]+", a.until_ticket.strip()) if a.until_ticket else ():
        ticket_done(ref, b)                        # a ticket that does not exist is refused now, not waited for
        own = ref.rpartition("-")[0].upper() in ("", "T", b.key.upper())
        if own and tid and id_num(norm_id(ref)) == id_num(norm_id(tid)):
            raise BoardError(f"{ref} cannot wait for itself")
        wake.setdefault("tickets", []).append(shown(norm_id(ref), b.key) if own else ref.upper())
    if a.waits_for:
        if not a.note:
            raise BoardError("--waits-for needs --note: what they have to say or do")
        wake["person"] = clean_title(a.waits_for)
    return wake


def _wake_args(x, implies: str = "") -> None:
    x.add_argument("--until-ticket", metavar="IDS",
                   help=f"park it until these tickets are done (comma list; another project's as KEY-12): dispatch requeues it then{implies}")
    x.add_argument("--until-file", metavar="PATH", help=f"park it until PATH exists: dispatch requeues it then{implies}")
    x.add_argument("--until-time", metavar="WHEN",
                   help="park it until WHEN (ISO time, HH:MM or +N[m|h|d]): dispatch requeues it then; "
                        "with several --until-…, whichever comes first")
    x.add_argument("--waits-for", metavar="PERSON", help=f"park it until this person has answered (--note says what); nothing requeues it by itself{implies}")


def wake_text(wake: dict) -> str:
    parts = ([f"{wake['file']} exists"] if wake.get("file") else []) + \
            ([f"{wake['time'][:16].replace('T', ' ')}"] if wake.get("time") else []) + \
            ([f"{', '.join(wake['tickets'])} done"] if wake.get("tickets") else []) + \
            ([f"{wake['person']} answers"] if wake.get("person") else [])
    return " or ".join(parts)


def wake_due(t: dict, at: _dt.datetime, b: Board | None = None) -> str:
    """Why a parked ticket's wake condition is met ("" = not yet, or it has none)."""
    w = t.get("wake") or {}
    if w.get("file") and Path(w["file"]).exists():
        return f"{w['file']} exists"
    if w.get("time"):
        try:
            if parse_time(w["time"]) <= at:
                return f"{w['time'][:16].replace('T', ' ')} passed"
        except ValueError:
            pass
    if w.get("tickets") and b:
        with contextlib.suppress(BoardError, OSError, ValueError):       # a board that cannot be read: not yet
            if all(ticket_done(x, b) for x in w["tickets"]):
                return f"{', '.join(w['tickets'])} done"
    return ""


# ---------------------------------------------------------------- store
class BoardError(Exception):
    pass


class Board:
    def __init__(self, state_dir: Path | None = None, key: str | None = None):
        self.dir = Path(state_dir or kit_state_dir()) / "board"
        self.archive_dir = self.dir / "archive"
        self._key = key            # the project's ticket key; default the current project's (key_of)

    @property
    def key(self) -> str:
        return self._key or key_of()

    @contextlib.contextmanager
    def lock(self):
        self.dir.mkdir(parents=True, exist_ok=True)
        with open(self.dir / ".lock", "a+") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)

    def _path(self, tid: str) -> Path:
        return self.dir / f"{norm_id(tid)}.json"

    def _write(self, t: dict) -> None:
        p = self._path(t["id"])
        old = self.archive_dir / p.name           # an archived ticket stays one file: a note keeps it there,
        stale = None                              # reopening it moves it back
        if old.is_file() and not p.exists():
            p, stale = (old, None) if t.get("status") == "done" else (p, old)
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(t, indent=1, ensure_ascii=False) + "\n")
        os.replace(tmp, p)
        if stale:
            stale.unlink()

    @staticmethod
    def _load(p: Path) -> dict:
        """One ticket file, or a BoardError that names it: a half-written or hand-edited file is said, not thrown."""
        try:
            t = json.loads(p.read_text())
        except (ValueError, OSError) as e:
            raise BoardError(f"{p.name} is not readable ({str(e)[:80]}); fix or remove {p}") from None
        if not (isinstance(t, dict) and t.get("id") == p.stem and t.get("status") in STATUSES
                and isinstance(t.get("notes", []), list)):
            raise BoardError(f"{p.name} is not readable (not a ticket: it needs its id and a status); fix or remove {p}")
        return t

    def get(self, tid: str) -> dict:
        tid = norm_id(tid, self._key)
        for p in (self._path(tid), self.archive_dir / f"{tid}.json"):
            if p.is_file():
                return self._load(p)
        raise BoardError(f"no ticket {shown(tid, self.key)}")

    def _files(self, include_archive: bool = False) -> list[Path]:
        dirs = [self.dir] + ([self.archive_dir] if include_archive else [])
        return [p for d in dirs if d.is_dir() for p in d.glob("T-*.json") if p.stem[2:].isdigit()]

    def all(self, include_archive: bool = False) -> list[dict]:
        out, bad = [], []
        for p in self._files(include_archive):
            try:
                out.append(self._load(p))
            except BoardError:
                bad.append(p.name)                     # `unreadable()` names it; one bad file never hides the rest
        self.last_unreadable = sorted(bad)
        return sorted(out, key=lambda t: id_num(t["id"]))

    def summaries(self, include_archive: bool = False) -> list[dict]:
        """The fields `ak list` shows, through a small index beside the tickets (`<board>/.index.json`): a file is
        parsed again only when it changed (inode, size, mtime), so listing thousands of tickets stays fast."""
        ip = self.dir / ".index.json"
        try:
            idx = json.loads(ip.read_text())
        except (OSError, ValueError):
            idx = {}
        idx = idx if isinstance(idx, dict) else {}
        new, out, bad, changed, seen = dict(idx), [], [], False, set()
        arch = str(self.archive_dir)
        for p in self._files(include_archive):
            try:
                st = p.stat()
            except OSError:
                continue
            key = ("archive/" if str(p.parent) == arch else "") + p.name
            sig = [st.st_ino, st.st_size, st.st_mtime_ns]
            e = idx.get(key)
            if isinstance(e, dict) and e.get("sig") == sig and isinstance(e.get("t"), dict):
                summary = e["t"]
            else:
                try:
                    t = self._load(p)
                except BoardError:
                    bad.append(p.name)
                    continue
                summary = {k: t.get(k) for k in SUMMARY_KEYS}
                new[key], changed = {"sig": sig, "t": summary}, True
            seen.add(key)
            out.append(summary)
        for key in [k for k in new if k not in seen and (include_archive or not k.startswith("archive/"))]:
            del new[key]
            changed = True
        if changed and self.dir.is_dir():
            with contextlib.suppress(OSError):
                tmp = ip.with_name(f".index.{os.getpid()}.tmp")
                tmp.write_text(json.dumps(new, ensure_ascii=False, separators=(",", ":")))
                os.replace(tmp, ip)
        self.last_unreadable = sorted(bad)
        return sorted(out, key=lambda t: id_num(t["id"]))

    def unreadable(self, include_archive: bool = False) -> list[str]:
        """File names of tickets `all()` had to leave out."""
        bad = []
        for p in self._files(include_archive):
            try:
                self._load(p)
            except BoardError:
                bad.append(p.name)
        return sorted(bad)

    def add(self, role: str, title: str, scope: str = "", details: str = "", priority: str = "P1",
            model: str = "", category: str = "", source: str = "", status: str = "new",
            by: str | None = None, tid: str | None = None, mirror: str = "", hold: str = "") -> dict:
        """`tid` and `mirror` are for the shared board: a ticket that lives on another machine's board keeps
        its id here (one id space) and is only shown, never queued."""
        check_status(status)
        check_priority(priority)
        if not role or not title:
            raise BoardError("a ticket needs --role and --title")
        role, title = check_role(role), clean_title(title)
        scope, details = clean_text(scope), clean_text(details)
        with self.lock():
            nf = self.dir / "next"
            n = int(nf.read_text().strip() or 1) if nf.is_file() else 1
            if tid:
                want = id_num(norm_id(tid))
                if self._taken(want):
                    raise BoardError(f"{shown(f'T-{want}', self.key)} is already on this board")
                n, nxt = want, max(n, want + 1)
            else:
                while self._taken(n):
                    n += 1
                nxt = n + 1
            nf.write_text(f"{nxt}\n")
            ts = now()
            t = {"id": f"T-{n}", "title": title, "role": role, "status": status, "priority": priority,
                 "owner": "", "category": category, "model": model, "from": source, "scope": scope,
                 "details": details, "created": ts, "updated": ts, "checkpoint": None, "claim": None,
                 "notes": [make_note(ts, by or me(), f"added ({status})")]}
            if mirror:
                t["mirror"] = mirror
            if hold:
                t["hold"] = hold
            self._write(t)
            return t

    def _taken(self, n: int) -> bool:
        return self._path(f"T-{n}").exists() or (self.archive_dir / f"T-{n}.json").exists()

    def renumber(self, tid: str, by: str | None = None, why: str = "", after: int = 0) -> dict:
        """Give a ticket the next free id above `after` (the shared board found its id used by another ticket)."""
        with self.lock():
            t = self.get(tid)
            old = t["id"]
            nf = self.dir / "next"
            n = max(int(nf.read_text().strip() or 1) if nf.is_file() else 1, after + 1)
            while self._taken(n):
                n += 1
            nf.write_text(f"{n + 1}\n")
            ts = now()
            t.update(id=f"T-{n}", updated=ts)
            t["notes"].append(make_note(ts, by or me(), f"was {old}" + (f": {why}" if why else "")))
            self._write(t)
            self._path(old).unlink()
            return t

    def _hold_check(self, t: dict, by_owner: bool, what: str) -> None:
        """A ticket imported from outside (`hold` = "owner") starts only on the owner's word. The board itself
        refuses, so no verb, plugin or chat gets round it; the owner's verbs pass by_owner=True and clear it."""
        if not t.get("hold"):
            return
        if not by_owner:
            raise BoardError(f"{shown(t['id'], self.key)} came in from GitHub and waits for the owner's OK: only the owner, from "
                             f"their own terminal or the web page, can {what} it (`ak answer {shown(t['id'], self.key)}`)")
        t.pop("hold", None)

    def update(self, tid: str, *, status: str | None = None, note: str | None = None,
               checkpoint: str | None = None, by: str | None = None, ask_owner: bool = False,
               by_owner: bool = False, wake: dict | None = None, **fields) -> dict:
        by = by or me()
        if status:
            check_status(status)
        if fields.get("title") is not None:
            fields["title"] = clean_title(fields["title"])
        for k in ("scope", "details"):
            if fields.get(k) is not None:
                fields[k] = clean_text(fields[k])
        if checkpoint is not None:
            checkpoint = clean_text(checkpoint)
        if fields.get("role") is not None:
            fields["role"] = check_role(fields["role"])
        if fields.get("priority") is not None:
            check_priority(fields["priority"])
        with self.lock():
            t = self.get(tid)
            ts = now()
            if (status in HOLD_LIFTS and status != t["status"]) or fields.get("owner"):
                self._hold_check(t, by_owner, "start work on")
            elif status and status != t["status"] and t.get("hold") and not by_owner:
                # no other status either (review, parked, blocked, done) before the owner has seen it;
                # notes are fine. The owner's other statuses keep the hold: only starting work lifts it.
                self._hold_check(t, False, "change the status of")
            if fields.get("owner") and (status or t["status"]) in QUEUED:
                raise BoardError(f"{shown(t['id'], self.key)} is queued ({status or t['status']}): a queued ticket has no owner; "
                                 f"use `ak board claim {t['id']} --owner NAME`, or set --status in-progress with it")
            if status and status != t["status"]:
                t["notes"].append(make_note(ts, by, f"status {t['status']} -> {status}"))
                if t["status"] == "done":
                    t.pop("done_at", None)        # reopened: it is not done any more
                t["status"] = status
                if status in ("blocked", "review"):
                    t.pop("decision", None)   # a new ask: the owner's old answer no longer applies
                    t.pop("ask", None)
                if status == "done":
                    t["done_at"] = ts
                if status in QUEUED:              # back in the queue: free for dispatch again, like requeue
                    t["owner"], t["claim"] = "", None
            if (status or t["status"]) != "parked":
                t.pop("wake", None)               # a wake condition belongs to a park only
            elif wake:
                t["wake"] = wake
                t["notes"].append(make_note(ts, by, "parked until " + wake_text(wake)))
            for k, v in fields.items():
                if v is not None:
                    t[k] = v
            if ask_owner:
                t["needs_owner"] = True
                t.pop("decision", None)
                if note:
                    t["ask"] = note               # the question the owner is shown (web.py)
                t["notes"].append(make_note(ts, by, "asks the owner"))
            if checkpoint:
                t["checkpoint"] = {"at": ts, "by": by, "text": checkpoint}
                t["notes"].append(make_note(ts, by, f"CHECKPOINT: {checkpoint}"))
            if note:
                t["notes"].append(make_note(ts, by, note))
            t["updated"] = ts
            self._write(t)
            return t

    def claim(self, tid: str, owner: str, account: str = "", pane: str = "", by: str | None = None) -> dict:
        with self.lock():
            t = self.get(tid)
            self._hold_check(t, False, "claim")
            if t.get("mirror"):
                raise BoardError(f"{shown(t['id'], self.key)} lives on another machine's board ({t['mirror']}); `ak take {shown(t['id'], self.key)}` "
                                 "to work on it here")
            if t["status"] not in QUEUED or t.get("owner"):
                raise BoardError(f"{shown(t['id'], self.key)} is not queued (status {t['status']}, owner {t.get('owner') or '-'})")
            ts = now()
            t.update(status="in-progress", owner=owner, updated=ts,
                     claim={"at": ts, "owner": owner, "account": account, "pane": pane, "boot": _boot_id()})
            t["notes"].append(make_note(ts, by or owner, f"claimed by {owner}"))
            self._write(t)
            return t

    def requeue(self, tid: str, note: str = "", by: str | None = None, by_owner: bool = False,
                wait_browser: bool = False, wake: dict | None = None) -> dict:
        with self.lock():
            t = self.get(tid)
            self._hold_check(t, by_owner, "requeue")
            ts = now()
            park = bool(wake or PARK_NOTE.match(note))   # queued, dispatch would restart it within seconds
            if park:
                t["notes"].append(make_note(ts, by or me(), f"status {t['status']} -> parked"))
            t.update(status="parked" if park else "triaged", owner="", claim=None, updated=ts)
            if not park:
                t.pop("wake", None)
            elif wake:
                t["wake"] = wake
                t["notes"].append(make_note(ts, by or me(), "parked until " + wake_text(wake)))
            if wait_browser:               # dispatch holds it while a web sign-in it needs is not live
                t["needs_browser"] = True
            if t.get("needs_browser"):     # each requeue starts a new wait (dispatch's priority hold)
                t["needs_browser_at"] = ts
            t["notes"].append(make_note(ts, by or me(), note if park else "requeued" + (f": {note}" if note else "")))
            self._write(t)
            return t

    def take(self, tid: str, owner: str | None = None, by_owner: bool = False) -> dict:
        """A person takes the ticket over: in-progress under their name, with a claim that has no chat pane,
        so dispatch never requeues it or starts an agent on it (TEAM-5). Also brings a shared-board ticket
        that lived on another machine to this one."""
        owner = owner or me()
        with self.lock():
            t = self.get(tid)
            if t["status"] == "done":
                raise BoardError(f"{shown(t['id'], self.key)} is done; reopen it first (`ak board set {shown(t['id'], self.key)} --status triaged`)")
            self._hold_check(t, by_owner, "take")
            ts = now()
            was = f"{t['status']}, owner {t.get('owner') or '-'}" + (", on another machine" if t.get("mirror") else "")
            t.pop("mirror", None)
            if t["status"] != "in-progress":
                t["notes"].append(make_note(ts, owner, f"status {t['status']} -> in-progress"))
            t.update(status="in-progress", owner=owner, updated=ts,
                     claim={"at": ts, "owner": owner, "account": "", "pane": "", "human": True})
            t["notes"].append(make_note(ts, owner, f"taken by {owner} (was {was})"))
            self._write(t)
            return t

    def wake_parked(self, at: _dt.datetime | None = None) -> list[tuple[str, str]]:
        """Requeue each parked ticket whose wake condition is met (its file exists, or its time has
        passed). Returns [(id, why)]. dispatch calls this before it decides."""
        at = at or _dt.datetime.now().astimezone()
        woke = []
        with self.lock():
            for t in self.all():
                why = wake_due(t, at, self) if t.get("status") == "parked" else ""
                if not why:
                    continue
                ts = now()
                t["notes"].append(make_note(ts, "dispatch", f"status parked -> triaged: woke, {why}"))
                t.pop("wake", None)
                t.update(status="triaged", owner="", claim=None, updated=ts, woke={"at": ts, "why": why})
                self._write(t)
                woke.append((t["id"], why))
        return woke

    def queued(self, role: str | None = None, tickets: list[dict] | None = None) -> list[dict]:
        q = [t for t in (self.all() if tickets is None else tickets) if t["status"] in QUEUED and not t.get("owner") and not t.get("mirror")
             and (not role or t["role"] == role)]
        return sorted(q, key=queue_key)

    def next(self, role: str | None = None) -> dict | None:
        q = self.queued(role)
        return q[0] if q else None

    def archive(self, days: int = ARCHIVE_AFTER_DAYS, at: _dt.datetime | None = None) -> list[str]:
        at = at or _dt.datetime.now().astimezone()
        moved = []
        with self.lock():
            self.archive_dir.mkdir(parents=True, exist_ok=True)
            for t in self.all():
                if t["status"] == "done" and at - parse_time(t.get("done_at") or t["updated"]) > _dt.timedelta(days=days):
                    os.replace(self._path(t["id"]), self.archive_dir / f"{t['id']}.json")
                    from agentrykit import attachments
                    attachments.archive_move(self, t["id"])
                    moved.append(t["id"])
        return moved


# ---------------------------------------------------------------- project ticket keys
# Tickets are stored as T-<n> (file, JSON id, chat names, branches), as before. Each project also has a short
# key (project.ticket_key, else derived from project.name): people see ACME-12, and ACME-12, T-12 and
# a bare 12 all name the same ticket inside that project.
KEY_RE = re.compile(r"[A-Z][A-Z0-9]{0,15}")
_ANY_ID = re.compile(r"([A-Za-z][A-Za-z0-9]{0,15})-(\d+)")


def derive_key(name: str) -> str:
    """The default key for a project name: its letters and digits, upper case ("acme-app" -> "ACMEAPP")."""
    k = re.sub(r"[^A-Za-z0-9]", "", str(name or "")).upper().lstrip("0123456789")[:16]
    return k or "T"


def ticket_key(cfg: dict | None = None) -> str:
    """This project's ticket key: project.ticket_key when set and well formed, else from project.name."""
    proj = (cfg if cfg is not None else kit_config()).get("project") or {}
    k = str(proj.get("ticket_key") or "").strip().upper()
    if KEY_RE.fullmatch(k):
        return k
    return derive_key(proj.get("name") or Path(proj.get("root") or ".").name)


_KEY_CACHE: dict = {}


def key_of(root: Path | str | None = None) -> str:
    """The ticket key of the project at `root` (default: this one), cached while its config file is unchanged.
    "T" when it cannot be read, so a broken config still shows tickets."""
    from agentrykit import util
    try:
        root = Path(root) if root else project_root()
        try:
            stamp = util.config_path(root).stat().st_mtime_ns
        except OSError:
            stamp = 0
        hit = _KEY_CACHE.get(str(root))
        if hit and hit[0] == stamp:
            return hit[1]
        k = ticket_key(kit_config(root))
        _KEY_CACHE[str(root)] = (stamp, k)
        return k
    except Exception:  # noqa: BLE001 - a label must never break a view
        return "T"


def shown(tid: str, key: str | None = None) -> str:
    """T-12 as people see it: ACME-12 (`key` default: this project's)."""
    try:
        n = id_num(norm_id(tid))
    except (BoardError, ValueError):
        return str(tid)
    return f"{key or key_of()}-{n}"


def norm_id(tid: str, key: str | None = None) -> str:
    """The stored id T-<n> for "12", "T-12" or "<KEY>-12". With `key` (this project's), another project's
    key is refused rather than read as this project's ticket of the same number."""
    tid = str(tid).strip()
    if tid.isdigit():
        return f"T-{tid}"
    m = _ANY_ID.fullmatch(tid)
    if not m:
        raise BoardError(f"bad ticket id {tid!r} (want <KEY>-<n>, T-<n> or <n>)")
    pre = m.group(1).upper()
    if key and pre not in ("T", key.upper()):
        raise BoardError(f"{tid} is not a ticket of this project (its tickets are {key}-<n>)")
    return f"T-{int(m.group(2))}" if pre != "T" else f"T-{m.group(2)}"


def id_num(tid: str) -> int:
    return int(tid[2:])


def queue_key(t: dict):
    """P0 first, then the oldest."""
    pr = t.get("priority") or "P1"
    return (PRIORITIES.index(pr) if pr in PRIORITIES else 1, t["created"], id_num(t["id"]))


def check_status(s: str) -> None:
    if s not in STATUSES:
        raise BoardError(f"bad status {s!r}; one of {', '.join(STATUSES)}")


def check_priority(p: str) -> None:
    if p not in PRIORITIES:
        raise BoardError(f"bad priority {p!r}; one of {', '.join(PRIORITIES)}")


_ESCAPES = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?|\x1b\[[0-?]*[ -/]*[@-~]|\x1b.?")
_ROLE = re.compile(r"[a-z][a-z0-9_-]{0,39}")


def clean_text(text) -> str:
    """Free text (scope, details, notes, a checkpoint): terminal escapes and control bytes go; line breaks
    and tabs stay, so a brief keeps its shape."""
    text = _ESCAPES.sub("", str(text if text is not None else ""))
    return "".join(c for c in text if c in "\n\t" or c.isprintable())


def clean_title(title: str) -> str:
    """A title is one line of plain text: terminal escapes and control characters go, whitespace collapses."""
    text = _ESCAPES.sub("", str(title))
    text = " ".join("".join(c if c.isprintable() else " " for c in text).split())
    if not text:
        raise BoardError("the title is empty")
    return text


def check_role(role: str) -> str:
    if not _ROLE.fullmatch(str(role)):
        raise BoardError(f"bad role {role!r}: a role is a plain name (lowercase letters, digits, '-' or '_')")
    return role


def role_hint(role: str, cfg: dict | None = None) -> str:
    """"" when `role` is enabled in this project. A kit role that is off gets a hint (the ticket would wait
    for ever); a name that is no role at all raises BoardError."""
    from agentrykit import config as C
    try:
        enabled = sorted((cfg if cfg is not None else kit_config()).get("roles") or {})
    except Exception:  # noqa: BLE001 - a broken config is `ak doctor`'s to report, not `ak add`'s
        return ""
    if not enabled or role in enabled:
        return ""
    if role in C.ALL_ROLES:
        return (f"note: role {role} is not enabled in this project, so nothing will pick this ticket up; "
                f"turn it on with `ak config set roles.{role}.kind team` (enabled: {', '.join(enabled)})")
    raise BoardError(f"no role {role!r} in this project; enabled: {', '.join(enabled)} "
                     f"(the kit also has: {', '.join(r for r in C.ALL_ROLES if r not in enabled)})")


# ---------------------------------------------------------------- render
def render_ticket(t: dict, notes: int | None = None, local: bool = False, key: str | None = None) -> str:
    """`local`: times as the viewer's clock reads them (the board pane); else the stored `YYYY-MM-DDTHH:MM`.
    `key`: the project's ticket key (default this project's)."""
    if local:
        from agentrykit import term
        at = term.local_hm
    else:
        def at(iso):
            return iso[:16]
    lines = [f"{shown(t['id'], key)}  [{SHOWN_STATUS.get(t['status'], t['status'])}]  {t['priority']}  {t['title']}",
             f"role: {t['role']}  owner: {t.get('owner') or '-'}  model: {t.get('model') or 'role default'}"
             + (f"  category: {t['category']}" if t.get("category") else "") + (f"  from: {t['from']}" if t.get("from") else ""),
             f"created {at(t['created'])}  updated {at(t['updated'])}"]
    if t.get("mirror"):
        lines += ["", f"ON ANOTHER MACHINE'S BOARD ({t['mirror']}): shown here, never started here. "
                      f"`ak take {shown(t['id'], key)}` to work on it on this machine."]
    if t.get("scope"):
        lines += ["", "SCOPE:", t["scope"]]
    if t.get("details"):
        lines += ["", "DETAILS:", t["details"]]
    if t.get("checkpoint"):
        c = t["checkpoint"]
        lines += ["", f"CHECKPOINT ({at(c['at'])}, {c['by']}): {c['text']}"]
    from agentrykit import web
    if t.get("decision") and web.decision_ok(t):
        d = t["decision"]
        lines += ["", f"DECISION ({at(d['at'])}, {d['by']}): {d['verdict']}" + (f": {d['text']}" if d.get("text") else "")]
    elif t.get("decision"):
        lines += ["", "NOT THE OWNER'S ANSWER: this ticket holds a decision the owner's web page did not sign; "
                      "it is ignored" + (" and the owner is still asked" if t.get("needs_owner") else "")]
    elif t.get("needs_owner") and t["status"] in ("review", "blocked"):
        lines += ["", "WAITING FOR THE OWNER (web decision queue)"]
    ns = t.get("notes") or []
    if notes is not None:
        ns = ns[-notes:]
    if ns:
        lines += ["", "NOTES:"] + [f"  {at(n['at'])} {who(n)}: {n['text']}" for n in ns]
    return "\n".join(lines)


def cost_footer(state: Path | None = None) -> str:
    """"\ncost today $4.20 of $20 cap: ok" for the board pane; "" when it cannot be worked out."""
    try:
        from agentrykit import budget
        root = project_root()
        cfg = kit_config(root)
        return "\n" + budget.status_line(root, cfg, Path(state) if state else kit_state_dir(root, cfg))
    except Exception:  # noqa: BLE001 - the board pane keeps drawing whatever the cost line hit
        return ""


def ticket_cost_line(state: Path, tid: str) -> list[str]:
    """["cost today $1.75 est"] for a ticket whose chats spent something today (from the cached figures)."""
    from agentrykit import budget
    usd = ((budget.cached(state) or {}).get("tickets") or {}).get(tid, 0)
    return [f"cost today ${usd:.2f} est"] if usd else []


def render_list(ts: list[dict], width: int | None = None, key: str | None = None) -> str:
    """One ticket per line. With `width` (a terminal), each line is cut with … instead of wrapping."""
    if not ts:
        return "(no tickets)"
    from agentrykit import term
    key = key or key_of()
    rows = [(shown(t["id"], key), SHOWN_STATUS.get(t["status"], t["status"]), t["priority"], t["role"], term.clean(t.get("owner") or "-")[:28], term.clip(term.clean((t["title"] or "")[:400]), 70)) for t in ts]
    w = [max(len(r[i]) for r in rows) for i in range(5)]
    lines = ["  ".join(r[i].ljust(w[i]) for i in range(5)) + "  " + r[5] for r in rows]
    if width:
        lines = [term.clip(x, width) for x in lines]
    return "\n".join(lines)


# ---------------------------------------------------------------- CLI
def _board(args) -> Board:
    return Board(getattr(args, "state", None) and Path(args.state))


def _cmd_add(a):
    if not getattr(a, "state", None) and not os.environ.get("AGENTRYKIT_STATE_DIR"):
        from agentrykit import util
        root = util.project_root()
        if not util.config_path(root).is_file():
            raise BoardError(f"{root} is not an AgentryKit project; run `ak init` in your repo first")
    hint = role_hint(check_role(a.role))
    b = _board(a)
    wake = park_wake(a, b)
    if a.status == "parked" and not wake:
        raise BoardError(f"not added: {PARK_NEEDS}")
    t = b.add(a.role, a.title, a.scope or "", a.details or "", a.priority, a.model or "", a.category or "",
              a.source or "", "parked" if wake else a.status)
    if wake:
        b.update(t["id"], note=a.note, wake=wake)
    print(shown(t["id"]))
    if hint:
        print(hint, file=sys.stderr)


def _filter(ts, a):
    if a.status:
        ts = [t for t in ts if t["status"] in a.status.split(",")]
    elif not a.all:
        ts = [t for t in ts if t["status"] != "done"]
    if a.role:
        ts = [t for t in ts if t["role"] == a.role]
    return ts


def _empty_line(b: "Board", a) -> str:
    if b.all(include_archive=True):
        return "No tickets match." + ("" if a.all else " Finished ones are hidden: ak list --all")
    return 'No tickets yet. Add one: ak add "what to do" (or tell your Assistant)'


def _cmd_list(a):
    b = _board(a)

    def fetch():
        return _filter(b.all(include_archive=a.all), a)
    if a.watch and not a.json:
        from agentrykit import boardpane

        def fetch():   # the pane also lists the last few days' done ids on one line
            ts = b.all(include_archive=a.all)
            return _filter(ts, a) + ([] if a.all or a.status else
                                     [t for t in boardpane.recent_done(ts) if not a.role or t["role"] == a.role])
        fetch = boardpane.when_changed(fetch, [b.dir] + ([b.archive_dir] if a.all else []))
        root = None if getattr(a, "state", None) else project_root()
        return boardpane.run(fetch, a.watch, root, board=b)   # no cost line here (cost is on the Status tab)
    if not a.json:                       # the table needs six fields: read them through the index, not every file
        def fetch():
            return _filter(b.summaries(include_archive=a.all), a)
    try:
        while True:
            width = shutil.get_terminal_size().columns if sys.stdout.isatty() else None
            ts = fetch()
            if not ts and not a.json:      # say why it is empty and what to do, not just "(no tickets)"
                print(_empty_line(b, a))
            else:
                print(json.dumps(ts, indent=1, ensure_ascii=False) if a.json else render_list(ts, width))
            bad = b.last_unreadable          # what fetch() just had to leave out (not a second read of every file)
            if bad:
                print(f"warning: {len(bad)} ticket file(s) not readable and not listed: {', '.join(bad)} (in {b.dir})",
                      file=sys.stderr)
            if not a.watch:
                return 0
            time.sleep(a.watch)
    except KeyboardInterrupt:
        return 0


def _cmd_show(a):
    from agentrykit import attachments, term
    b = _board(a)
    t = b.get(a.id)
    print(json.dumps(t, indent=1, ensure_ascii=False) if a.json
          else term.safe_text("\n".join([render_ticket(t)] + ticket_cost_line(b.dir.parent, t["id"])
                              + attachments.render(b, t))))


def _cmd_attach(a):
    from agentrykit import attachments
    b = _board(a)
    if a.diff:
        if a.files:
            raise BoardError("give files or --diff, not both")
        t = attachments.attach_diff(b, a.id, a.diff, a.caption or "")
    else:
        t = attachments.attach(b, a.id, a.files, a.caption or "")
    print(f"{t['id']}: {len(t['attachments'])} attachment(s)")


DONE_ROLES = ("reviewer", "main")     # plus the project's top chat; the owner at a plain shell always may


def _owner_name(name: str | None) -> bool:
    return bool(name) and bool(re.search(r"\bowner\b", name, re.I))


def chat_check(a, verb: str, cfg: dict | None = None) -> None:
    """What a chat may not do with a board verb, decided here rather than only by the guard.
    The chat is found by its environment or by any process above it (agentrykit/owner.py), so
    `env -u AGENTRYKIT_ROLE` changes nothing."""
    from agentrykit import owner
    from agentrykit import roles as RO
    role = owner.chat_role()
    if not role:
        return
    if verb == "take":
        raise BoardError("taking a ticket over is for a person (no agent is started on it again); a chat "
                         "claims with `ak board claim`, or asks in its ticket")
    if _owner_name(getattr(a, "owner", None)):
        raise BoardError(f"the name {a.owner!r} is reserved for the owner; a chat names itself")
    if verb == "set" and getattr(a, "status", None) == "done":
        try:
            top = RO.top_role(kit_config() if cfg is None else cfg)
        except Exception:  # noqa: BLE001 - no readable config: only the fixed roles may
            top = ""
        if role not in DONE_ROLES and role not in (top, "lead"):     # the top chat and the lead act as the owner
            raise BoardError(f"done is for a reviewer, the top chat, the lead or the owner, not the {role} chat: set "
                             "--status review with your evidence")


def _cmd_set(a):
    hint = role_hint(check_role(a.role)) if a.role else ""
    b = _board(a)
    chat_check(a, "set")
    fields = (a.status, a.checkpoint, a.title, a.scope, a.details, a.priority, a.model, a.owner, a.role)
    if b.get(a.id).get("mirror") and (any(fields) or a.ask_owner):
        raise BoardError(f"{shown(a.id)} lives on another machine's board; the next `ak board sync` would undo "
                         f"this change. `ak take {shown(a.id)}` first (a --note alone is fine)")
    wake = park_wake(a, b, a.id)
    if wake:
        if a.status not in (None, "parked"):
            raise BoardError("--until-… and --waits-for are for a park: use --status parked (or leave --status out)")
        a.status = "parked"
    elif a.status == "parked" and not b.get(a.id).get("wake"):
        raise BoardError(f"not parked: {PARK_NEEDS}")
    t = b.update(a.id, status=a.status, note=a.note, checkpoint=a.checkpoint, title=a.title, scope=a.scope,
                         details=a.details, priority=a.priority, model=a.model, owner=a.owner, role=a.role,
                         ask_owner=a.ask_owner, by_owner=owner_session(), wake=wake or None)
    print(f"{t['id']} [{SHOWN_STATUS.get(t['status'], t['status'])}]"
          + (f" until {wake_text(t['wake'])}" if t.get("wake") else ""))
    if hint:
        print(hint, file=sys.stderr)


def _cmd_requeue(a):
    b = _board(a)
    wake = park_wake(a, b, a.id)
    if not wake and PARK_NOTE.match(a.note or ""):
        raise BoardError(f"not parked: {PARK_NEEDS}")
    t = b.requeue(a.id, a.note or "", by_owner=owner_session(), wait_browser=a.wait_browser, wake=wake)
    if t["status"] == "parked":
        print(f"{t['id']} [parked] not requeued: it waits until {wake_text(t['wake'])}; "
              f"`ak board set {t['id']} --status triaged` puts it back in the queue when it is ready")
    else:
        print(f"{t['id']} [{SHOWN_STATUS.get(t['status'], t['status'])}] requeued")
    stop_after_requeue(t["id"], f"{t['id']} was parked by {me()}" if t["status"] == "parked"
                       else f"{t['id']} was requeued by {me()}; a fresh chat takes it over")


def stop_after_requeue(tid: str, why: str) -> None:
    """A ticket requeued from outside its chat (the lead, the owner, a palette key) closes its old chat at once:
    while that chat lives, dispatch never starts a fresh one ("its previous chat is still running"),
    and a chat stuck at a prompt never retires by itself. The chat's own requeue (a handover) is left alone:
    it runs `ak retire` next."""
    import os
    if os.environ.get("AGENTRYKIT_TICKET", "") == tid:
        return
    try:
        _stop_chat(tid, why)
    except Exception as e:  # noqa: BLE001 - the requeue stands; reap closes the chat on its next pass
        print(f"its old chat was not stopped ({e}); reap closes it on its next pass")


def _cmd_take(a):
    chat_check(a, "take")
    b = _board(a)
    t = b.take(a.id, a.owner, by_owner=owner_session())
    print(f"{t['id']} [in-progress] taken by {t['owner']}; no agent will be started on it (`ak release {t['id']}` gives it back)")
    _stop_chat(t["id"], f"{t['owner']} took {t['id']} over")


def _stop_chat(tid: str, why: str) -> None:
    """Stop the ticket's running worker chat so two do not work on it: a cockpit pane is asked to checkpoint and
    retire (closed after 5 s), a headless run gets SIGTERM, as `ak stop` does."""
    import os
    import signal
    from agentrykit import launch as L
    cfg = kit_config()
    for w in L.running_workers(cfg):
        if w.get("ticket") != tid:
            continue
        try:
            if w.get("headless"):
                os.kill(int(w["pid"]), signal.SIGTERM)
            else:
                L.retire_pane(cfg, w["pane"], why, grace=5)
            print(f"stopping its chat ({w['pane']})")
        except (OSError, ValueError, KeyError, L.LaunchError) as e:
            print(f"its chat in {w['pane']} was not stopped ({e}): close it so two do not work on it")


def _cmd_release(a):
    b = _board(a)
    if not (b.get(a.id).get("claim") or {}).get("human"):
        raise BoardError(f"{shown(a.id)} is not taken by a person (`ak take`); `ak board requeue` puts a ticket "
                         "back in the queue")
    t = b.requeue(a.id, f"released by {me()}" + (f": {a.note}" if a.note else ""),
                  by_owner=owner_session())
    print(f"{t['id']} [{SHOWN_STATUS.get(t['status'], t['status'])}] released, back in the queue")


def _cmd_claim(a):
    chat_check(a, "claim")
    t = _board(a).claim(a.id, a.owner or me())
    print(f"{t['id']} claimed by {t['owner']}")


def _cmd_next(a):
    b = _board(a)
    t = b.next(a.role)
    if not t:
        return 1
    if a.claim:
        t = b.claim(t["id"], a.owner or me())
    print(shown(t["id"]))


def _cmd_archive(a):
    moved = _board(a).archive(a.days)
    print(f"archived {len(moved)}" + (": " + " ".join(moved) if moved else ""))


def _wrap(fn):
    verb = fn.__name__.removeprefix("_cmd_").removesuffix("_checked")

    def run(a):
        try:
            from agentrykit import akd
            if akd.agent_side():      # strict tier: the agent user asks akd
                return akd.client_board(verb, a)
            if isinstance(getattr(a, "id", None), str):   # KEY-12, T-12 or 12; another project's key is refused
                a.id = norm_id(a.id, None if getattr(a, "state", None) else key_of())
            return fn(a) or 0
        except BoardError as e:
            # `ak add …` says "ak add:", `ak board add …` says "ak board:"
            print(f"ak {getattr(a, 'command', None) or 'board'}: {e}", file=sys.stderr)
            return 2
    return run


def register(sub) -> None:
    p = sub.add_parser("board", help="tickets: add, list, show, set, attach, requeue, take, release, claim, next, archive, sync")
    p.add_argument("--state", help=argparse.SUPPRESS)
    s = p.add_subparsers(dest="board_cmd", metavar="<verb>")
    p.set_defaults(func=lambda a: (p.print_help(), 0)[1])
    _register_verbs(s)
    from agentrykit import shared_board  # optional team board (GitHub Issues), `ak board sync`
    shared_board.register_verb(s)
    # the everyday verbs also work at the top level (`ak add "fix login"`)
    _register_verbs(sub, only=TOP_LEVEL_VERBS)


TOP_LEVEL_VERBS = ("add", "list", "show", "set", "requeue", "take", "release")


def _cmd_add_checked(a):
    title = a.title or a.title_pos
    if not title:
        raise BoardError('a title is needed: ak add "<what to build>" (or --title)')
    if a.title and a.title_pos:
        raise BoardError("give the title once (positional or --title)")
    a.title = title
    return _cmd_add(a)


def _register_verbs(s, only: tuple[str, ...] | None = None) -> None:
    def add_parser(name, **kw):
        # a parser for a verb outside `only` goes nowhere (keeps one list of verbs for both places)
        return s.add_parser(name, **kw) if only is None or name in only else argparse.ArgumentParser(add_help=False)

    x = add_parser("add", help="add a ticket, print its id")
    x.add_argument("title_pos", nargs="?", metavar="title")
    x.add_argument("--role", default="developer", help="default developer")
    x.add_argument("--title")
    x.add_argument("--scope")
    x.add_argument("--details")
    x.add_argument("--priority", default="P1", choices=PRIORITIES)
    x.add_argument("--model", help="overrides the role's model for this ticket (e.g. sonnet for small, clear work)")
    x.add_argument("--category")
    x.add_argument("--from", dest="source", help="parent ticket or source")
    x.add_argument("--status", default="new", choices=STATUSES)
    x.add_argument("--note")
    _wake_args(x)
    x.set_defaults(func=_wrap(_cmd_add_checked))

    x = add_parser("list", help="list tickets (done hidden unless --all)")
    x.add_argument("--status", help="comma list")
    x.add_argument("--role")
    x.add_argument("--all", action="store_true", help="include done and archived")
    x.add_argument("--json", action="store_true")
    x.add_argument("--watch", type=float, metavar="SEC", help="redraw every SEC seconds (cockpit board pane)")
    x.set_defaults(func=_wrap(_cmd_list))

    x = add_parser("show", help="show one ticket")
    x.add_argument("id")
    x.add_argument("--json", action="store_true")
    x.set_defaults(func=_wrap(_cmd_show))

    x = add_parser("set", help="change status/fields, append a note or checkpoint")
    x.add_argument("id")
    x.add_argument("--status", choices=STATUSES)
    x.add_argument("--note")
    x.add_argument("--checkpoint", help="where the work stands; a restarted worker reads this first")
    for f in ("title", "scope", "details", "model", "owner", "role"):
        x.add_argument(f"--{f}")
    x.add_argument("--priority", choices=PRIORITIES)
    x.add_argument("--ask-owner", action="store_true",
                   help="put this ticket in the owner's decision queue (the web page); a blocked one the top chat cannot answer goes there the same way. "
                        "--note is what the owner reads, on Home too: start with one plain sentence that says what to "
                        "do (\"Approve a new colour for the sign-in page.\"), no ids, paths or commands in it")
    _wake_args(x, " (implies --status parked)")
    x.set_defaults(func=_wrap(_cmd_set))

    x = add_parser("attach", help="attach evidence (screenshots, recording, log, diff) to a ticket")
    x.add_argument("id")
    x.add_argument("files", nargs="*", metavar="file")
    x.add_argument("--caption")
    x.add_argument("--diff", metavar="BRANCH", help="record the branch as a diff reference instead of files")
    x.set_defaults(func=_wrap(_cmd_attach))

    x = add_parser("requeue", help="put a ticket back in the queue (clears owner)")
    x.add_argument("id")
    x.add_argument("--note")
    _wake_args(x)
    x.add_argument("--wait-browser", action="store_true",
                   help="it needs a web sign-in: dispatch holds it while one in dispatch.browser_signins is not live")
    x.set_defaults(func=_wrap(_cmd_requeue))

    x = add_parser("take", help="take a ticket over yourself: dispatch will not requeue it or start an agent on it")
    x.add_argument("id")
    x.add_argument("--owner", help="default: you")
    x.set_defaults(func=_wrap(_cmd_take))

    x = add_parser("release", help="give a taken ticket back to the queue")
    x.add_argument("id")
    x.add_argument("--note")
    x.set_defaults(func=_wrap(_cmd_release))

    x = add_parser("claim", help="claim a queued ticket")
    x.add_argument("id")
    x.add_argument("--owner")
    x.set_defaults(func=_wrap(_cmd_claim))

    x = add_parser("taskbox", help="the cockpit's task box: type a task, Enter files it (the top chat routes it)")
    x.set_defaults(func=lambda a: __import__("agentrykit.taskbox", fromlist=["_cmd"])._cmd(a))

    x = add_parser("next", help="print the next queued ticket for a role (exit 1 if none)")
    x.add_argument("--role")
    x.add_argument("--claim", action="store_true")
    x.add_argument("--owner")
    x.set_defaults(func=_wrap(_cmd_next))

    x = add_parser("archive", help=f"move tickets done more than N days ago into archive/ (default {ARCHIVE_AFTER_DAYS})")
    x.add_argument("--days", type=int, default=ARCHIVE_AFTER_DAYS)
    x.set_defaults(func=_wrap(_cmd_archive))
