"""Import a flat-JSON board into AgentryKit, check that nothing was lost, and export it back.

    ak import board board.json archive.json [--inbox INBOX.md] [--by NAME] [--role-map a=b] [--dry-run] [--force]
    ak import verify [--out report.json]          # the no-loss table, source vs AK, every row must be equal
    ak export board [--out DIR]                   # AK -> the same flat JSON (and INBOX.md), default <state>/export/

The source is any JSON file that is either a list of tickets or a dict holding one (`{"next": 42, "tickets": [...]}`).
A ticket is a dict with an `id` "T-<n>"; notes are strings `"YYYY-MM-DDTHH:MM text"` or dicts `{at, text, ...}`.

Copy-in only: the source files are read, never written. Ticket files are written directly (not through
`Board.add`), so titles, scopes and note text stay byte for byte. What has no AK home is kept on the ticket under
`import` (the original key order, nulls, unknown fields, the `session` string), which is how `export` gives the
same JSON back. Re-running is idempotent: an unchanged source ticket is skipped, a changed one replaces a ticket
AK has not touched since, and a ticket changed on both sides is a conflict that is reported, not overwritten
(`--force` overwrites).

Field map: `source` -> `from`; `[P0]`/`[P1]`/`[P2]` (also `[4.0 P1]`) in the title -> `priority` (the title stays; a ticket made in AK exports with `[Pn] ` in front of a title that has no `[P`);
`session` "<uuid>@<where>" -> `<state>/chats/<role>-T-<n>` (the uuid) + `import.session` (verbatim). Naive times
(`2026-10-18T04:12`) are stored as they are and read as local time. A role the project does not have stays on the
ticket and is listed, so it can be created (`ak roles new <name> --from developer`).
"""
from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import os
import re
import sys
from pathlib import Path

from agentrykit import board as B

FORMAT = "board-json"
DEFAULT_BY = "import"
NOTE_RE = re.compile(r"(\d{4}-\d\d-\d\dT\d\d:\d\d) (.*)\Z", re.S)
MINUTE_RE = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d\Z")
PRI_RE = re.compile(r"\[(?:[^\[\]]*\s)?(P[012])\]")
FIELD_MAP = {"source": "from"}                  # source key -> AK key
CORE = ("id", "title", "category", "scope", "role", "owner", "status", "details", "model", "created", "updated",
        "done_at")
HASHED = CORE + ("source", "session")           # the per-ticket field hash (no-loss table)
NEW_KEYS = ("id", "title", "category", "scope", "role", "owner", "status", "source", "details", "created", "updated",
            "done_at", "model", "notes")        # key order for a ticket made in AK, when exported


class ImportError_(B.BoardError):
    pass


# ---------------------------------------------------------------- small helpers
def canon(obj) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def sha(text: str | bytes) -> str:
    return hashlib.sha256(text.encode() if isinstance(text, str) else text).hexdigest()


def meta_path(state: Path) -> Path:
    return Path(state) / "import" / "board-json.json"


def report_path(state: Path) -> Path:
    return Path(state) / "import" / "import-report.json"


def load_meta(state: Path) -> dict:
    p = meta_path(state)
    return json.loads(p.read_text()) if p.is_file() else {}


def _save_meta(state: Path, meta: dict) -> None:
    p = meta_path(state)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(meta, indent=1, ensure_ascii=False) + "\n")
    os.replace(tmp, p)


def priority_of(title) -> str:
    m = PRI_RE.search(title) if isinstance(title, str) else None
    return m.group(1) if m else "P1"


def minute(s) -> str:
    """A time as the source writes it: local `YYYY-MM-DDTHH:MM` (AK's own times are converted, naive ones kept)."""
    if not isinstance(s, str) or not s or MINUTE_RE.match(s):
        return s
    try:
        return B.parse_time(s).astimezone().strftime("%Y-%m-%dT%H:%M")
    except ValueError:
        return s


def chat_file(state: Path, role: str, tid: str) -> Path:
    """Where AK keeps a worker chat's session id (share.chat_id with key `role:T-n`)."""
    return Path(state) / "chats" / re.sub(r"[^A-Za-z0-9._-]", "-", f"{role}:{tid}")


def _format_of(raw: str, obj) -> dict:
    """How the source file was written, so the export can give the same bytes back."""
    for indent in (2, 1, 4, None):
        for ea in (False, True):
            s = json.dumps(obj, indent=indent, ensure_ascii=ea)
            if raw in (s, s + "\n"):
                return {"indent": indent, "ensure_ascii": ea, "newline": raw.endswith("\n"), "exact": True}
    return {"indent": 2, "ensure_ascii": False, "newline": raw.endswith("\n"), "exact": False}


def read_source(path: Path) -> tuple[dict, list[dict], str]:
    """(file info, tickets, raw text) of one source file."""
    path = Path(path)
    raw = path.read_text()
    try:
        obj = json.loads(raw)
    except ValueError as e:
        raise ImportError_(f"{path} is not JSON ({str(e)[:80]})") from None
    info = {"path": str(path.resolve()), "stem": path.stem, "sha256": sha(raw.encode())}
    if isinstance(obj, list):
        info.update(shape="list")
        tickets = obj
    elif isinstance(obj, dict):
        lk = next((k for k, v in obj.items() if isinstance(v, list) and v and isinstance(v[0], dict) and "id" in v[0]),
                  "tickets" if isinstance(obj.get("tickets"), list) else None)
        if lk is None:
            raise ImportError_(f"{path}: no list of tickets in it (expected a list, or a dict with a `tickets` list)")
        info.update(shape="dict", keys=list(obj), list_key=lk,
                    other={k: v for k, v in obj.items() if k != lk})
        tickets = obj[lk]
    else:
        raise ImportError_(f"{path}: expected a list of tickets or a dict holding one")
    bad = [i for i, t in enumerate(tickets) if not (isinstance(t, dict) and isinstance(t.get("id"), str)
                                                     and re.fullmatch(r"T-\d+", t["id"]))]
    if bad:
        raise ImportError_(f"{path}: {len(bad)} entr{'y' if len(bad) == 1 else 'ies'} without an id T-<n> "
                           f"(first at index {bad[0]})")
    info["format"] = _format_of(raw, obj)
    return info, tickets, raw


# ---------------------------------------------------------------- source -> AK
def note_in(n, by: str, created: str) -> dict:
    if isinstance(n, str):
        m = NOTE_RE.match(n)
        if m:
            return {"at": m.group(1), "by": by, "text": m.group(2)}
        return {"at": created, "by": by, "text": n, "raw": True}
    if isinstance(n, dict):
        out = dict(n)
        out.setdefault("at", created)
        out.setdefault("text", "")
        out.setdefault("by", by)
        out["import_keys"] = list(n)
        return out
    return {"at": created, "by": by, "text": canon(n), "import_json": True}


def ticket_in(src: dict, *, stem: str, pos: int, by: str, role_map: dict) -> dict:
    """One source ticket as an AK ticket (with `import` holding what AK has no field for)."""
    imp: dict = {"format": FORMAT, "file": stem, "pos": pos, "by": by, "keys": list(src), "src_sha": sha(canon(src))}
    t: dict = {}
    extra, nulls = {}, []
    for k, v in src.items():
        if k == "notes":
            continue
        if k == "session":
            imp["session"] = v
            continue
        ak = FIELD_MAP.get(k, k)
        if k in CORE or k in FIELD_MAP:
            if v is None:
                nulls.append(k)
                v = ""
            t[ak] = v
        else:
            extra[k] = v
    if nulls:
        imp["null"] = nulls
    if extra:
        imp["extra"] = extra
    role = t.get("role") or "developer"
    mapped = role_map.get(role, role)
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,39}", mapped):
        mapped = re.sub(r"[^a-z0-9_-]", "-", mapped.lower()).strip("-")[:40] or "developer"
        if not mapped[0].isalpha():
            mapped = "r" + mapped[:39]
    if mapped != t.get("role"):
        imp["role"], imp["role_as"] = t.get("role"), mapped
    status = t.get("status")
    if status not in B.STATUSES:
        imp["status"] = status
        status = "parked"
    created = t.get("created") or ""
    out = {"id": src["id"], "title": t.get("title", ""), "role": mapped, "status": status,
           "priority": priority_of(t.get("title")), "owner": t.get("owner", ""), "category": t.get("category", ""),
           "model": t.get("model", ""), "from": t.get("from", ""), "scope": t.get("scope", ""),
           "details": t.get("details", ""), "created": created, "updated": t.get("updated") or created,
           "checkpoint": None, "claim": None,
           "notes": [note_in(n, by, created) for n in (src.get("notes") or [])]}
    if "done_at" in t:
        out["done_at"] = t["done_at"]
    out["import"] = imp
    imp["ak_sha"] = ak_sha(out)
    return out


def ak_sha(t: dict) -> str:
    """The AK ticket's hash as the import wrote it (without the hash itself): a later edit in AK changes it."""
    c = dict(t)
    c["import"] = {k: v for k, v in (t.get("import") or {}).items() if k != "ak_sha"}
    return sha(canon(c))


def touched_in_ak(t: dict) -> bool:
    return ak_sha(t) != (t.get("import") or {}).get("ak_sha")


def _where(board: B.Board, tid: str) -> Path | None:
    for p in (board._path(tid), board.archive_dir / f"{tid}.json"):
        if p.is_file():
            return p
    return None


def _write_at(p: Path, t: dict) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(t, indent=1, ensure_ascii=False) + "\n")
    os.replace(tmp, p)


def import_board(state: Path, files: list[Path], *, by: str = DEFAULT_BY, role_map: dict | None = None,
                 dry_run: bool = False, force: bool = False, known_roles: set | None = None) -> dict:
    """Copy the tickets of `files` into the board at `state`. Returns a summary (nothing written on dry_run)."""
    state = Path(state)
    role_map = role_map or {}
    board = B.Board(state)
    before = {str(Path(f).resolve()): sha(Path(f).read_bytes()) for f in files}
    sources = [read_source(Path(f)) for f in files]
    stems = [i["stem"] for i, _, _ in sources]
    if len(set(stems)) != len(stems):
        raise ImportError_(f"two source files share a name ({', '.join(stems)}): export would not know which is which")
    seen: dict[str, str] = {}
    for info, tickets, _ in sources:
        for t in tickets:
            if t["id"] in seen:
                raise ImportError_(f"{t['id']} is in {seen[t['id']]} and {info['stem']}: one id, one ticket")
            seen[t["id"]] = info["stem"]
    s = {"files": [i["path"] for i, _, _ in sources], "tickets": 0, "new": 0, "updated": 0, "unchanged": 0,
         "conflicts": [], "notes": 0, "chats": 0, "chat_kept": [], "next": None, "roles": {}, "dry_run": dry_run}
    nxt = 0
    with board.lock():
        for info, tickets, _ in sources:
            if info["shape"] == "dict":
                n = info["other"].get("next")
                if isinstance(n, int):
                    nxt = max(nxt, n)
            archive_file = "archive" in info["stem"].lower()
            for pos, src in enumerate(tickets):
                t = ticket_in(src, stem=info["stem"], pos=pos, by=by, role_map=role_map)
                s["tickets"] += 1
                s["notes"] += len(t["notes"])
                s["roles"][t["role"]] = s["roles"].get(t["role"], 0) + 1
                nxt = max(nxt, B.id_num(t["id"]) + 1)
                p = _where(board, t["id"])
                if p is None:
                    p = (board.archive_dir if archive_file and t["status"] == "done" else board.dir) / f"{t['id']}.json"
                    s["new"] += 1
                else:
                    try:
                        old = json.loads(p.read_text())
                    except ValueError:
                        old = {}
                    oi = old.get("import") or {}
                    if oi.get("format") != FORMAT:
                        s["conflicts"].append(f"{t['id']}: a ticket made in AgentryKit already has this id")
                        continue
                    if oi.get("src_sha") == t["import"]["src_sha"] and oi.get("by") == by and not touched_in_ak(old):
                        s["unchanged"] += 1
                        continue
                    if touched_in_ak(old) and not force:
                        if oi.get("src_sha") != t["import"]["src_sha"]:
                            s["conflicts"].append(f"{t['id']}: changed in the source and in AgentryKit")
                        else:
                            s["unchanged"] += 1           # only AK moved on: AK's copy is the newer one
                        continue
                    s["updated"] += 1
                if not dry_run:
                    _write_at(p, t)
                sess = t["import"].get("session")
                if isinstance(sess, str) and sess:
                    uid = sess.split("@", 1)[0]
                    cf = chat_file(state, t["role"], t["id"])
                    if cf.is_file() and cf.read_text().strip() != uid:
                        s["chat_kept"].append(t["id"])     # AK has its own chat for it now: keep that one
                    else:
                        s["chats"] += 1
                        if not dry_run and not cf.is_file():
                            cf.parent.mkdir(parents=True, exist_ok=True)
                            cf.write_text(uid + "\n")
        nf = board.dir / "next"
        cur = int(nf.read_text().strip() or 1) if nf.is_file() else 1
        s["next"] = max(cur, nxt)
        if not dry_run:
            board.dir.mkdir(parents=True, exist_ok=True)
            if s["next"] != cur or not nf.is_file():
                nf.write_text(f"{s['next']}\n")
            meta = load_meta(state)
            meta.update(format=FORMAT, by=by, role_map=role_map, at=B.now(),
                        files={i["stem"]: {k: v for k, v in i.items()} | {"order": n} for n, (i, _, _) in
                               enumerate(sources)})
            _save_meta(state, meta)
    after = {str(Path(f).resolve()): sha(Path(f).read_bytes()) for f in files}
    s["source_untouched"] = before == after
    if known_roles is not None:
        s["missing_roles"] = sorted(r for r in s["roles"] if r not in known_roles)
    return s


# ---------------------------------------------------------------- AK -> source
def note_out(n: dict, by: str) -> object:
    if "import_keys" in n:
        return {k: n.get(k) for k in n["import_keys"]}
    if n.get("raw"):
        return n["text"]
    if n.get("import_json"):
        return json.loads(n["text"])
    at = minute(n.get("at") or "")
    text = n.get("text", "")
    if n.get("by") not in (by, None):
        text = f"{B.who(n)}: {text}"
    return f"{at} {text}"


def ticket_out(t: dict, *, by: str, state: Path | None = None) -> dict:
    """An AK ticket back in the source's shape: the imported keys in their order, or NEW_KEYS for one made in AK."""
    imp = t.get("import") or {}
    if imp.get("format") != FORMAT:
        imp = {}
    keys = imp.get("keys") or [k for k in NEW_KEYS if k != "model" or t.get("model")]
    nulls = set(imp.get("null") or ())
    extra = imp.get("extra") or {}
    out = {}
    for k in keys:
        if k == "notes":
            out[k] = [note_out(n, imp.get("by", by)) for n in t.get("notes") or []]
        elif k == "session":
            out[k] = imp.get("session", "")
        elif k in extra:
            out[k] = extra[k]
        elif k == "role" and "role_as" in imp and t.get("role") == imp["role_as"]:
            out[k] = imp["role"]
        elif k == "status" and "status" in imp and t.get("status") == "parked":
            out[k] = imp["status"]
        else:
            v = t.get(FIELD_MAP.get(k, k), "")
            if k in nulls and v == "":
                v = None
            if k in ("created", "updated", "done_at"):
                v = minute(v)
            out[k] = v
    if not imp and t.get("priority") and isinstance(out.get("title"), str) and "[P" not in out["title"]:
        out["title"] = f"[{t['priority']}] {out['title']}"   # the source orders and gates by [Pn] in the title
    return out


def export_board(state: Path, out_dir: Path | None = None, *, write: bool = True) -> dict:
    """Write each imported file back (same name, same shape, same formatting) into `out_dir`.
    Tickets made in AK go into the first dict-shaped file (the live board). Returns {stem: (path, text)}."""
    state = Path(state)
    meta = load_meta(state)
    files = meta.get("files") or {}
    if not files:
        raise ImportError_("nothing was imported here yet (ak import board <json…>)")
    by = meta.get("by", DEFAULT_BY)
    board = B.Board(state)
    stems = sorted(files, key=lambda s: files[s].get("order", 0))
    home = next((s for s in stems if files[s]["shape"] == "dict"), stems[0])
    groups: dict[str, list] = {s: [] for s in stems}
    for t in board.all(include_archive=True):
        imp = t.get("import") or {}
        stem = imp.get("file") if imp.get("format") == FORMAT and imp.get("file") in groups else home
        key = (0, imp["pos"]) if imp.get("format") == FORMAT and stem == imp.get("file") else (1, B.id_num(t["id"]))
        groups[stem].append((key, ticket_out(t, by=by, state=state)))
    nf = board.dir / "next"
    ak_next = int(nf.read_text().strip() or 1) if nf.is_file() else 1
    out_dir = Path(out_dir) if out_dir else state / "export"
    result = {}
    for s in stems:
        info = files[s]
        ts = [x for _, x in sorted(groups[s], key=lambda kv: kv[0])]
        if info["shape"] == "dict":
            obj = {}
            for k in info["keys"]:
                if k == info["list_key"]:
                    obj[k] = ts
                elif k == "next":
                    obj[k] = max(ak_next, info["other"].get("next") or 0)
                else:
                    obj[k] = info["other"][k]
        else:
            obj = ts
        fmt = info.get("format") or {}
        text = json.dumps(obj, indent=fmt.get("indent", 2), ensure_ascii=fmt.get("ensure_ascii", False))
        if fmt.get("newline"):
            text += "\n"
        path = out_dir / Path(info["path"]).name
        result[s] = (path, text)
    if meta.get("inbox"):
        from agentrykit import inbox as IB
        result["__inbox__"] = (out_dir / Path(meta["inbox"]["path"]).name, IB.export_md(state))
    if write:
        out_dir.mkdir(parents=True, exist_ok=True)
        for path, text in result.values():
            path.write_text(text)
    return result


# ---------------------------------------------------------------- no-loss table
def metrics(files: dict[str, list], nxt) -> dict:
    """The numbers for a set of tickets in the source shape ({stem: [ticket, ...]})."""
    ts = [t for s in files for t in files[s]]
    by_status: dict = {}
    per, notes_l, field_l = [], [], []
    notes = sessions = models = 0
    for t in ts:
        by_status[t.get("status")] = by_status.get(t.get("status"), 0) + 1
        ns = t.get("notes") or []
        notes += len(ns)
        per.append(f"{t['id']}:{len(ns)}")
        for n in ns:
            if isinstance(n, str):
                m = NOTE_RE.match(n)
                at, text = (m.group(1), m.group(2)) if m else ("", n)
            elif isinstance(n, dict):
                at, text = n.get("at", ""), n.get("text", "")
            else:
                at, text = "", canon(n)
            notes_l.append(f"{t['id']}\t{at}\t{text}")
        field_l.append(f"{t['id']}\t{sha(canon({k: t[k] for k in HASHED if k in t}))}")
        sessions += 1 if t.get("session") else 0
        models += 1 if "model" in t else 0
    return {"tickets total": len(ts), "by status": dict(sorted(by_status.items(), key=lambda kv: str(kv[0]))),
            "per file": {s: len(files[s]) for s in sorted(files)},
            "notes total": notes, "notes per ticket (sha256)": sha("\n".join(sorted(per))),
            "note text (sha256)": sha("\n".join(sorted(notes_l))),
            "ticket fields (sha256)": sha("\n".join(sorted(field_l))),
            "next id": nxt, "session kept": sessions, "model kept": models,
            "tickets canonical (sha256)": sha(canon({s: sorted(files[s], key=lambda t: B.id_num(t["id"]))
                                                     for s in sorted(files)}))}


def verify(state: Path, sources: list[Path] | None = None, inbox_src: Path | None = None) -> dict:
    """Recompute both sides now and compare every row. `ok` only when every row is equal."""
    state = Path(state)
    meta = load_meta(state)
    files = meta.get("files") or {}
    if sources is None:
        sources = [Path(files[s]["path"]) for s in sorted(files, key=lambda s: files[s].get("order", 0))]
    if not sources:
        raise ImportError_("nothing was imported here yet (ak import board <json…>)")
    src_files, src_next, src_raw = {}, None, {}
    for f in sources:
        info, tickets, raw = read_source(Path(f))
        src_files[info["stem"]] = tickets
        src_raw[info["stem"]] = (info, raw)
        if info["shape"] == "dict" and isinstance(info["other"].get("next"), int):
            src_next = max(src_next or 0, info["other"]["next"])
    exported = export_board(state, write=False)
    ak_files: dict[str, list] = {}
    ak_next = None
    ak_only = 0
    src_ids = {t["id"] for ts in src_files.values() for t in ts}
    for stem, (_, text) in exported.items():
        if stem == "__inbox__":
            continue
        obj = json.loads(text)
        if isinstance(obj, dict):
            lk = files[stem]["list_key"]
            ts = obj[lk]
            if isinstance(obj.get("next"), int):
                ak_next = max(ak_next or 0, obj["next"])
        else:
            ts = obj
        ak_only += sum(1 for t in ts if t["id"] not in src_ids)
        ak_files[stem] = [t for t in ts if t["id"] in src_ids]
    a, b = metrics(src_files, src_next), metrics(ak_files, ak_next)
    rows = [{"check": k, "source": a[k], "ak": b[k], "equal": a[k] == b[k]} for k in a]
    board = B.Board(state)
    chats = sum(1 for ts in src_files.values() for t in ts if t.get("session")
                and _chat_ok(state, board, t))
    rows.append({"check": "session -> chat file", "source": a["session kept"], "ak": chats,
                 "equal": chats == a["session kept"]})
    for stem, (info, raw) in src_raw.items():
        text = exported.get(stem, (None, ""))[1]
        rows.append({"check": f"{stem} bytes (sha256)", "source": info["sha256"], "ak": sha(text.encode()),
                     "equal": info["sha256"] == sha(text.encode()), "info": True})
        if stem in files:
            same = files[stem]["sha256"] == info["sha256"]
            rows.append({"check": f"{stem} unchanged since import", "source": files[stem]["sha256"],
                         "ak": info["sha256"], "equal": same, "info": True})
    inbox_meta = meta.get("inbox")
    if inbox_src or inbox_meta:
        from agentrykit import inbox as IB
        p = Path(inbox_src or inbox_meta["path"])
        si = IB.parse_md(p.read_text()) if p.is_file() else []
        ai = [i for i in IB.load(state) if i.get("imported")]
        rows += [{"check": "inbox items", "source": len(si), "ak": len(ai), "equal": len(si) == len(ai)},
                 {"check": "inbox items + marks (sha256)", "source": IB.digest(si), "ak": IB.digest(ai),
                  "equal": IB.digest(si) == IB.digest(ai)}]
    ok = all(r["equal"] for r in rows if not r.get("info"))
    rep = {"at": B.now(), "state": str(state), "sources": [str(Path(f).resolve()) for f in sources],
           "ak_only_tickets": ak_only, "ok": ok, "rows": rows}
    return rep


def _chat_ok(state: Path, board: B.Board, src: dict) -> bool:
    try:
        t = board.get(src["id"])
    except B.BoardError:
        return False
    return chat_file(state, t["role"], t["id"]).is_file()


def render_report(rep: dict) -> str:
    def short(v):
        s = json.dumps(v, ensure_ascii=False) if not isinstance(v, str) else v
        return s[:16] + "…" if len(s) > 60 and not s.startswith("{") else s
    lines = [f"{'OK' if rep['ok'] else 'DIFFERENT'}: source vs AgentryKit ({rep['state']})"]
    for r in rep["rows"]:
        mark = "=" if r["equal"] else ("~" if r.get("info") else "≠")
        lines.append(f"  {mark} {r['check']}: {short(r['source'])}" + ("" if r["equal"] else f"  |  ak {short(r['ak'])}"))
    if rep.get("ak_only_tickets"):
        lines.append(f"  + {rep['ak_only_tickets']} ticket(s) made in AgentryKit (not in the source; export adds them)")
    lines.append("  (= equal · ≠ lost or changed · ~ informational)")
    return "\n".join(lines)


def write_report(state: Path, rep: dict, out: Path | None = None) -> Path:
    p = Path(out) if out else report_path(state)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(rep, indent=1, ensure_ascii=False) + "\n")
    return p


def render_summary(s: dict) -> str:
    head = "DRY RUN (nothing written): " if s["dry_run"] else ""
    lines = [f"{head}{s['tickets']} tickets ({s['new']} new, {s['updated']} updated, {s['unchanged']} unchanged), "
             f"{s['notes']} notes, {s['chats']} chat ids, next id T-{s['next']}"]
    if s["conflicts"]:
        lines.append(f"{len(s['conflicts'])} conflict(s), left as they are (--force overwrites):")
        lines += [f"  {c}" for c in s["conflicts"][:20]] + (["  …"] if len(s["conflicts"]) > 20 else [])
    if s.get("chat_kept"):
        lines.append(f"{len(s['chat_kept'])} ticket(s) already have their own AgentryKit chat (kept)")
    if s.get("missing_roles"):
        lines.append("roles not in this project yet (the tickets keep them): " + ", ".join(s["missing_roles"])
                     + " — add one with: ak roles new <name> --from developer")
    if not s.get("source_untouched", True):
        lines.append("WARNING: a source file changed while it was read (a live board?); run the import again")
    return "\n".join(lines)


# ---------------------------------------------------------------- CLI
def _state(a) -> Path:
    return Path(a.state) if getattr(a, "state", None) else B.kit_state_dir()


def _known_roles() -> set | None:
    try:
        from agentrykit import config as C
        return set(C.load(B.project_root(), required=False).roles())
    except Exception:  # noqa: BLE001 - only for a hint
        return None


def _role_map(pairs) -> dict:
    out = {}
    for p in pairs or []:
        if "=" not in p:
            raise ImportError_(f"--role-map wants old=new, got {p!r}")
        k, v = p.split("=", 1)
        out[k.strip()] = B.check_role(v.strip())
    return out


def _cmd_import_board(a) -> int:
    state = _state(a)
    s = import_board(state, [Path(f) for f in a.files], by=a.by, role_map=_role_map(a.role_map),
                     dry_run=a.dry_run, force=a.force, known_roles=_known_roles())
    print(render_summary(s))
    if a.inbox:
        from agentrykit import inbox as IB
        print(IB.render_import(IB.import_md(state, Path(a.inbox), dry_run=a.dry_run)))
    if a.dry_run:
        return 1 if s["conflicts"] else 0
    rep = verify(state)
    p = write_report(state, rep)
    print(render_report(rep))
    print(f"report: {p}")
    return 0 if rep["ok"] and not s["conflicts"] else 1


def _cmd_verify(a) -> int:
    state = _state(a)
    rep = verify(state, [Path(f) for f in a.board] if a.board else None, Path(a.inbox) if a.inbox else None)
    p = write_report(state, rep, Path(a.out) if a.out else None)
    print(render_report(rep))
    print(f"report: {p}")
    return 0 if rep["ok"] else 1


def _cmd_export(a) -> int:
    state = _state(a)
    res = export_board(state, Path(a.out) if a.out else None)
    for path, _ in res.values():
        print(path)
    return 0


def _wrap(fn):
    def run(a):
        try:
            return fn(a)
        except B.BoardError as e:
            print(f"ak: {e}", file=sys.stderr)
            return 2
    return run


def register(sub) -> None:
    p = sub.add_parser("import", help="bring another tool's board in (copy-in, never move): board, verify")
    p.add_argument("--state", help=argparse.SUPPRESS)
    s = p.add_subparsers(dest="import_cmd", metavar="<what>")
    p.set_defaults(func=lambda a: (p.print_help(), 0)[1])
    x = s.add_parser("board", help="tickets from flat JSON files (a list, or a dict with `tickets`)")
    x.add_argument("files", nargs="+", metavar="json")
    x.add_argument("--inbox", help="also import a markdown inbox ('- ' items, '→ T-n' marks)")
    x.add_argument("--by", default=DEFAULT_BY, help=f"author written on imported notes (default {DEFAULT_BY})")
    x.add_argument("--role-map", action="append", metavar="OLD=NEW", help="rename a role on the way in (repeatable)")
    x.add_argument("--dry-run", action="store_true", help="say what would change, write nothing")
    x.add_argument("--force", action="store_true", help="overwrite tickets changed in AgentryKit since the import")
    x.add_argument("--state", help=argparse.SUPPRESS)
    x.set_defaults(func=_wrap(_cmd_import_board))
    x = s.add_parser("verify", help="the no-loss table: source vs AgentryKit, every row equal (writes import-report.json)")
    x.add_argument("--board", nargs="+", metavar="json", help="source files (default: the ones imported)")
    x.add_argument("--inbox", help="source inbox (default: the one imported)")
    x.add_argument("--out", help="report path (default <state>/import/import-report.json)")
    x.add_argument("--state", help=argparse.SUPPRESS)
    x.set_defaults(func=_wrap(_cmd_verify))

    p = sub.add_parser("export", help="write the board back in an imported tool's format: board")
    p.add_argument("--state", help=argparse.SUPPRESS)
    s = p.add_subparsers(dest="export_cmd", metavar="<what>")
    p.set_defaults(func=lambda a: (p.print_help(), 0)[1])
    x = s.add_parser("board", help="the imported JSON files (+ inbox), new tickets included; default <state>/export/")
    x.add_argument("--out", help="folder to write into (never the source files unless you name their folder)")
    x.add_argument("--state", help=argparse.SUPPRESS)
    x.set_defaults(func=_wrap(_cmd_export))


# ---------------------------------------------------------------- TUI (board pane key I)
def tui_menu(root, *, ask=input, say=print, state: Path | None = None) -> None:
    """The board pane's import screen: re-import (dry run or real), verify, export. No shell command needed;
    the first import asks for the file paths, later ones reuse them."""
    state = Path(state) if state else B.kit_state_dir(Path(root) if root else None)
    meta = load_meta(state)
    paths = [meta["files"][s]["path"] for s in sorted(meta.get("files") or {},
                                                        key=lambda s: meta["files"][s].get("order", 0))]
    inbox = (meta.get("inbox") or {}).get("path")
    say("Import / verify / export" + (f"  (from {', '.join(paths)})" if paths else ""))
    say("  1 import, dry run   2 import   3 verify (no-loss table)   4 export   Enter back")
    c = ask("> ").strip()
    if c not in ("1", "2", "3", "4"):
        return
    if c in ("1", "2"):
        if not paths:
            got = ask("JSON file(s) to import, space-separated: ").split()
            paths = [os.path.expanduser(p) for p in got]
            got = ask("Markdown inbox to import too (Enter for none): ").strip()
            inbox = os.path.expanduser(got) if got else None
        if not paths:
            return
        s = import_board(state, [Path(p) for p in paths], by=meta.get("by", DEFAULT_BY),
                         role_map=meta.get("role_map") or {}, dry_run=c == "1", known_roles=_known_roles())
        say(render_summary(s))
        if inbox:
            from agentrykit import inbox as IB
            say(IB.render_import(IB.import_md(state, Path(inbox), dry_run=c == "1")))
        if c == "2":
            rep = verify(state)
            say(render_report(rep))
            say(f"report: {write_report(state, rep)}")
    elif c == "3":
        rep = verify(state)
        say(render_report(rep))
        say(f"report: {write_report(state, rep)}")
    else:
        for path, _ in export_board(state).values():
            say(f"wrote {path}")
    ask("Enter to go back ")
