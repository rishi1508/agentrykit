"""`ak tokens`: token usage and estimated cost from Claude Code transcripts (owner: C).

Transcripts live in <Claude config dir>/projects/<slug>*/**/*.jsonl, where slug is the
absolute repo path with every non-alphanumeric char replaced by '-'. Sub-agent
transcripts sit in <session>/subagents/ and inherit their parent's role/ticket.
Costs are estimates from a price table (USD per million tokens).
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import re
import statistics
import time
from pathlib import Path

from agentrykit._ccommon import cfg_get, git, load_config, now, parse_ts, read_events, repo_root

# [input, output, cache_write, cache_read] USD per million tokens
DEFAULT_PRICES = {
    "opus": [5.0, 25.0, 6.25, 0.5],
    "sonnet": [3.0, 15.0, 3.75, 0.3],
    "haiku": [1.0, 5.0, 1.25, 0.1],
    # Official prices (platform.claude.com/docs/en/about-claude/pricing, 22 Dec 2026); the longest matching key wins.
    "opus-5-6": [4.0, 20.0, 5.0, 0.2],
    "opus-5-5": [4.0, 20.0, 5.0, 0.2],
    "sonnet-5-6": [2.0, 10.0, 2.5, 0.1],
    "sonnet-5-5": [2.0, 10.0, 2.5, 0.1],
}
TICKET_RE = re.compile(r"\b[A-Z][A-Z0-9]*-\d+\b")
ROLE_RE = re.compile(r"(\w+) · ")
FIELDS = ("input", "output", "cache_w", "cache_r")
GROUPS = ("day", "role", "ticket", "model")


def slug(path: str | Path) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", str(Path(path).resolve()))


def parse_since(s: str | _dt.datetime | None) -> _dt.datetime | None:
    """'24h', '7d', '30m' or an ISO date/time -> aware datetime. None/'' -> None."""
    if s is None or isinstance(s, _dt.datetime):
        return s
    s = s.strip()
    if not s:
        return None
    m = re.fullmatch(r"(\d+)([mhd])", s)
    if m:
        n, unit = int(m.group(1)), m.group(2)
        unit = {"m": "minutes", "h": "hours", "d": "days"}[unit]
        return now() - _dt.timedelta(**{unit: n})
    try:
        t = _dt.datetime.fromisoformat(s)
    except ValueError:
        raise ValueError(f"bad --since value: {s!r} (use 24h, 7d or YYYY-MM-DD)")
    return t if t.tzinfo else t.astimezone()


def account_dirs(cfg: dict) -> list[Path]:
    from agentrykit import account as A
    dirs = A.configured(cfg)
    if not dirs:
        dirs = [os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude"]
    return [Path(os.path.expanduser(d)) for d in dirs]


def transcript_dirs(root: Path, cfg: dict) -> list[Path]:
    """Project transcript dirs for the repo root and its linked worktrees."""
    slugs = {slug(root)}
    try:
        for line in git("worktree", "list", "--porcelain", cwd=root, check=False).splitlines():
            if line.startswith("worktree "):
                slugs.add(slug(line[len("worktree "):]))
    except Exception:
        pass
    starts, out = tuple(slugs), []
    for acct in dict.fromkeys(account_dirs(cfg)):
        try:                                   # one listing, names only: there can be thousands of old chats
            with os.scandir(acct / "projects") as it:
                out += [acct / "projects" / n for n in sorted(e.name for e in it if e.name.startswith(starts) and e.is_dir())]
        except OSError:
            continue
    return out


def price_table(cfg: dict | None = None) -> dict:
    table = {k: list(v) for k, v in DEFAULT_PRICES.items()}
    for k, v in (cfg_get(cfg or {}, "tokens.prices", {}) or {}).items():
        table[k.lower()] = [float(x) for x in v]
    return table


def cost(model: str, usage: dict, prices: dict | None = None) -> tuple[float, bool]:
    """(USD estimate, unknown_model). '<synthetic>' is free; an unknown model uses opus prices."""
    if model == "<synthetic>":
        return 0.0, False
    prices = prices or DEFAULT_PRICES
    m = (model or "").lower()
    name = next((k for k in sorted(prices, key=len, reverse=True) if k in m), None)
    p = prices.get(name) if name else prices.get("opus", DEFAULT_PRICES["opus"])
    usd = sum(usage.get(f, 0) * p[i] for i, f in enumerate(FIELDS)) / 1e6
    return usd, name is None


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(c.get("text", "") for c in content
                         if isinstance(c, dict) and c.get("type") == "text")
    return ""


def attribute(text: str) -> tuple[str, str]:
    """(role, ticket) from a session's first prompt, e.g. 'acme-app Developer · T-12'."""
    t = TICKET_RE.search(text or "")
    r = ROLE_RE.search(text or "")
    return (r.group(1) if r else "unknown"), (t.group(0) if t else "-")


_open = open  # indirection so tests can count file reads

# the home tick scans every transcript each budget refresh (5 min, per project). Transcripts are
# append-only JSONL, so keep what each file yielded and read only the bytes added since the last scan.
# path -> [inode, bytes parsed, file_attr or None, events, first bytes, floor, sessions seen]
# events = ("a", sid, attr) | ("r", sid, mid, ts, model, (in, out, cache_w, cache_r), parsed ts)
# A long chat holds tens of thousands of replies and a caller asks for today's: a reply older than `floor` is not
# kept, except each session's first (scan's first_ctx). The floor is the longest period this process asked for.
_FILES: dict[str, list] = {}
_KEEP = {"sec": 0.0}


HEAD = 256


def _parse(f: Path, sub: bool, entry: list) -> None:
    """Parse `f`'s complete new lines into the entry (the scan rules, unchanged); a file rewritten in place
    (different first bytes) starts over. A half-written last line waits for the next scan."""
    with _open(f, "rb") as fh:
        head = fh.read(HEAD)
        if entry[1] and not head.startswith(entry[4]):
            entry[1:] = [0, None, [], b"", entry[5], set()]
        if len(entry[4]) < HEAD:
            entry[4] = head
        fh.seek(entry[1])
        for raw in fh:
            if not raw.endswith(b"\n"):
                break
            entry[1] += len(raw)
            _event(f, sub, entry, raw)


_WHEN = re.compile(rb'"timestamp":"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z)"')


def _skip(entry: list, raw: bytes) -> bool:
    """A line that surely gives no event, told from its bytes. Decoding a day's old lines took 47 s of CPU."""
    if b'"usage"' not in raw:
        return True
    if not entry[6] or entry[5] <= 0:
        return False
    when = _WHEN.findall(raw)                       # any of them could be the line's own: all must be too old
    return (bool(when) and len(when) == raw.count(b'"timestamp"') and max(when) < _iso_z(entry[5])
            and any(b'"sessionId":"%s"' % sid.encode() in raw for sid in entry[6]))


def _iso_z(ts: float) -> bytes:
    return _dt.datetime.fromtimestamp(ts, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z").encode()


def _event(f: Path, sub: bool, entry: list, raw: bytes) -> None:
    """One transcript line -> at most one event."""
    events, off = entry[3], entry[1]
    if (sub or entry[2] is not None) and _skip(entry, raw):
        return
    try:
        obj = json.loads(raw.decode("utf-8", errors="replace"))
    except ValueError:
        return
    if not isinstance(obj, dict):
        return
    sid = obj.get("sessionId") or (f.parent.parent.name if sub else f.stem)
    msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
    if obj.get("type") == "user" and entry[2] is None and not sub:
        text = _text(msg.get("content"))
        if text.strip():
            entry[2] = attribute(text)
            events.append(("a", sid, entry[2]))
        return
    usage = msg.get("usage")
    if obj.get("type") != "assistant" or not isinstance(usage, dict):
        return
    try:
        u = (int(usage.get("input_tokens") or 0), int(usage.get("output_tokens") or 0),
             int(usage.get("cache_creation_input_tokens") or 0), int(usage.get("cache_read_input_tokens") or 0))
    except (TypeError, ValueError):
        return
    mid = msg.get("id") or obj.get("uuid") or f"{f}:{off}"
    ts = obj.get("timestamp", "")
    t = parse_ts(ts)
    if sid in entry[6] and t.timestamp() < entry[5]:
        return
    entry[6].add(sid)
    events.append(("r", sid, mid, ts, msg.get("model") or "", u, t))


def _events(f: Path, sub: bool, since_ts: float | None = None) -> list:
    """This file's events, reading only what was appended since the last scan (re-read if replaced/truncated).
    A file last written before `since_ts` holds nothing newer (a parent outlives its subagents): skipped, not kept."""
    key = str(f)
    try:
        st = f.stat()
    except OSError:
        _FILES.pop(key, None)
        return []
    if since_ts is not None and st.st_mtime < since_ts:
        _FILES.pop(key, None)
        return []
    need = float("-inf") if since_ts is None else since_ts
    _KEEP["sec"] = max(_KEEP["sec"], time.time() - need)
    floor = time.time() - _KEEP["sec"]
    entry = _FILES.get(key)
    if entry is None or entry[0] != st.st_ino or st.st_size < entry[1] or entry[5] > need + 1:   # + 1: rounding
        entry = _FILES[key] = [st.st_ino, 0, None, [], b"", floor, set()]
    elif floor > entry[5] + 3600:                     # time went on: let go of what no caller asks for any more
        first: set[str] = set()
        entry[3] = [e for e in entry[3] if e[0] == "a" or e[1] not in first and not first.add(e[1])
                    or e[6].timestamp() >= floor]
        entry[5] = floor
    if st.st_size > entry[1]:
        try:
            _parse(f, sub, entry)
        except OSError:
            pass
    return entry[3]


def _prune(dirs, files: set[str]) -> None:
    """Forget files that left these dirs (other dirs' entries belong to other callers)."""
    roots = tuple(str(Path(d)).rstrip("/") + "/" for d in dirs)
    for key in [k for k in _FILES if k.startswith(roots) and k not in files]:
        del _FILES[key]


COPY_MIN = 1 << 20


def _copies(files: list[Path], since_ts: float | None) -> set[Path]:
    """A chat's file can lie in two config folders: the same bytes, or the first part of them. Of files with one name only the longest is read. Told by the size and the bytes at both ends."""
    named: dict[str, list] = {}
    for f in files:
        try:
            st = f.stat()
        except OSError:
            continue
        if st.st_size >= COPY_MIN and (since_ts is None or st.st_mtime >= since_ts):
            named.setdefault(f.name, []).append((st.st_size, f))
    out: set[Path] = set()
    for same in named.values():
        if len(same) < 2:
            continue
        size, longest = max(same, key=lambda x: x[0])
        try:
            with _open(longest, "rb") as a:
                for n, f in same:
                    if f is longest:
                        continue
                    with _open(f, "rb") as b:
                        if a.seek(0) == b.seek(0) and a.read(HEAD) == b.read(HEAD) and \
                                a.seek(max(0, n - 4096)) == b.seek(max(0, n - 4096)) and a.read(4096) == b.read(4096):
                            out.add(f)
        except OSError:
            continue
    return out


def scan(dirs, since=None, prices: dict | None = None) -> list[dict]:
    """One record per assistant message.id (last seen wins), newer than `since`."""
    since = parse_since(since)
    dirs = list(dirs)
    files = sorted({f for d in dirs for f in Path(d).rglob("*.jsonl")})
    files.sort(key=lambda f: "/subagents/" in f.as_posix())  # parents first, for inheritance
    since_ts = since.timestamp() - 60 if since else None   # a minute of slack for clock/mtime rounding
    copies = _copies(files, since_ts)
    files = [f for f in files if f not in copies]
    _prune(dirs, {str(f) for f in files})
    attr: dict[str, tuple[str, str]] = {}
    first_id: dict[str, str] = {}
    recs: dict[str, tuple] = {}
    for f in files:
        sub = "/subagents/" in f.as_posix()
        for ev in _events(f, sub, since_ts):
            if ev[0] == "a":
                attr.setdefault(ev[1], ev[2])
                continue
            if not sub:
                first_id.setdefault(ev[1], ev[2])
            recs[ev[2]] = ev + (sub,)
    out = []
    for _, sid, mid, ts, model, u, t, sub in recs.values():
        if since and t < since:
            continue
        uu = dict(zip(FIELDS, u))
        usd, unknown = cost(model, uu, prices)
        role, ticket = attr.get(sid, ("unknown", "-"))
        out.append({"id": mid, "ts": ts, "session": sid, "model": model, "subagent": sub, **uu,
                    "usd": usd, "unknown_model": unknown, "role": role, "ticket": ticket,
                    "first_ctx": sum(u) - u[1] if first_id.get(sid) == mid else None})
    out.sort(key=lambda r: r["ts"])
    return out


def _group(r: dict, by: str) -> str:
    if by == "day":
        return parse_ts(r["ts"]).astimezone().date().isoformat()
    return str(r.get(by) or "-")


def summarize(records: list[dict], by: str = "day") -> list[dict]:
    """Rows {group, sessions, input, output, cache_w, cache_r, usd, unknown_model}, sorted by group."""
    if by not in GROUPS:
        raise ValueError(f"--by must be one of {', '.join(GROUPS)}")
    rows: dict[str, dict] = {}
    for r in records:
        g = _group(r, by)
        row = rows.setdefault(g, {"group": g, "sessions": set(), **{f: 0 for f in FIELDS},
                                  "usd": 0.0, "unknown_model": False})
        row["sessions"].add(r["session"])
        for f in FIELDS:
            row[f] += r[f]
        row["usd"] += r["usd"]
        row["unknown_model"] |= r["unknown_model"]
    out = [dict(v, sessions=len(v["sessions"]), usd=round(v["usd"], 4)) for v in rows.values()]
    return sorted(out, key=lambda v: v["group"])


def stats(records: list[dict]) -> dict:
    ctx = sorted(r["first_ctx"] for r in records if r.get("first_ctx") is not None)
    total = sum(r["usd"] for r in records)
    sub = sum(r["usd"] for r in records if r["subagent"])
    p90 = ctx[min(len(ctx) - 1, int(round(0.9 * (len(ctx) - 1))))] if ctx else 0
    return {"usd": round(total, 4), "sessions": len({r["session"] for r in records}),
            "first_ctx_median": int(statistics.median(ctx)) if ctx else 0, "first_ctx_p90": p90,
            "subagent_share": round(sub / total, 4) if total else 0.0,
            "unknown_models": sorted({r["model"] for r in records if r["unknown_model"]})}


def merges(root: Path, since) -> int:
    return sum(1 for e in read_events(root, parse_since(since)) if e.get("kind") == "merged")


def daily_line(root: Path, cfg: dict, since="24h", dirs=None) -> str:
    """'2026-11-11 24h: $42.10 est · 9 sessions · 3 merges · $14.03/merge'."""
    label = since if isinstance(since, str) else since.isoformat(timespec="minutes")
    recs = scan(dirs if dirs is not None else transcript_dirs(root, cfg), since, price_table(cfg))
    s, m = stats(recs), merges(root, since)
    tail = f"{m} merges · ${s['usd'] / m:.2f}/merge" if m else "no merges"
    day = now().astimezone().date().isoformat()
    return f"{day} {label}: ${s['usd']:.2f} est · {s['sessions']} sessions · {tail}"


def _n(x: int) -> str:
    for div, suf in ((1e9, "B"), (1e6, "M"), (1e3, "k")):
        if x >= div:
            return f"{x / div:.1f}{suf}"
    return str(x)


def format_table(rows: list[dict], st: dict) -> str:
    head = ["group", "sessions", "input", "output", "cache_w", "cache_r", "$est"]
    body = [[r["group"] + ("*" if r["unknown_model"] else ""), str(r["sessions"]),
             *(_n(r[f]) for f in FIELDS), f"{r['usd']:.2f}"] for r in rows]
    w = [max(len(x[i]) for x in [head, *body]) for i in range(len(head))]
    fmt = lambda cells: "  ".join(c.ljust(w[0]) if i == 0 else c.rjust(w[i])
                                  for i, c in enumerate(cells))
    lines = [fmt(head), *map(fmt, body)]
    lines.append(f"total ${st['usd']:.2f} est over {st['sessions']} sessions"
                 f" · first-call context median {_n(st['first_ctx_median'])}, p90 {_n(st['first_ctx_p90'])}"
                 f" · sub-agents {st['subagent_share'] * 100:.0f}% of $")
    if st["unknown_models"]:
        lines.append("* unknown model priced as opus: " + ", ".join(st["unknown_models"]))
    lines.append("Costs are estimates from list prices, not a bill.")
    return "\n".join(lines)


MERGE_TRIES = ("merged", "gate_failed", "pre_gate_failed", "conflict")


def report(root: Path, cfg: dict, since="7d", dirs=None, tickets: list[dict] | None = None) -> dict:
    """TEAM-18: cost per ticket, cycle time and failure rate over `since`.
    cost: transcript estimates grouped by ticket; cycle time: created -> done for tickets finished in range;
    failures: merge tries that did not merge (gate, pre-gate, conflict) and chats that died at start."""
    from agentrykit import board as B
    from agentrykit import dispatch as D
    start = parse_since(since)
    recs = scan(dirs if dirs is not None else transcript_dirs(root, cfg), since, price_table(cfg))
    cost = sorted((r for r in summarize(recs, "ticket") if r["group"] != "-"), key=lambda r: -r["usd"])
    if tickets is None:
        tickets = B.board_for(root, cfg).all(include_archive=True)
    hours = []
    for t in tickets:
        if t.get("status") == "done" and t.get("done_at") and t.get("created"):
            done = parse_ts(t["done_at"])
            if start is None or done >= start:
                hours.append(max(0.0, (done - parse_ts(t["created"])).total_seconds() / 3600))
    hours.sort()
    tries = {k: 0 for k in MERGE_TRIES}
    for e in read_events(root, start):
        if e.get("kind") in tries:
            tries[e["kind"]] += 1
    n_tries = sum(tries.values())
    dead = 0
    for t in tickets:
        for note in t.get("notes") or []:
            if note.get("by") == "dispatch" and note.get("text", "").startswith(D._FAILED_START) \
                    and (start is None or parse_ts(note.get("at", "")) >= start):
                dead += 1
    return {"since": since, "usd": round(sum(r["usd"] for r in cost), 4), "tickets": cost,
            "done": len(hours),
            "cycle_hours_median": round(statistics.median(hours), 1) if hours else None,
            "cycle_hours_p90": round(hours[min(len(hours) - 1, int(round(0.9 * (len(hours) - 1))))], 1) if hours else None,
            "merge_tries": n_tries, "merge_failures": n_tries - tries["merged"], "merge_failure_rate":
            round((n_tries - tries["merged"]) / n_tries, 3) if n_tries else None,
            "failures_by_kind": {k: v for k, v in tries.items() if k != "merged" and v}, "dead_starts": dead,
            "estimate": True}


def format_report(r: dict, top: int = 10) -> str:
    lines = [f"Report, last {r['since']} (costs are estimates from list prices, not a bill)"]
    if r["tickets"]:
        lines.append(f"Cost per ticket (${r['usd']:.2f} in all):")
        lines += [f"  {x['group']:10} ${x['usd']:8.2f}  {x['sessions']} session(s)" for x in r["tickets"][:top]]
        if len(r["tickets"]) > top:
            lines.append(f"  … {len(r['tickets']) - top} more (ak tokens report --json)")
    else:
        lines.append("Cost per ticket: no chat usage in range")
    lines.append(f"Cycle time: {r['done']} ticket(s) done, median {r['cycle_hours_median']} h, "
                 f"p90 {r['cycle_hours_p90']} h" if r["done"] else "Cycle time: no ticket finished in range")
    if r["merge_tries"]:
        why = ", ".join(f"{v} {k.replace('_', ' ')}" for k, v in r["failures_by_kind"].items())
        lines.append(f"Failure rate: {r['merge_failures']} of {r['merge_tries']} merge tries failed "
                     f"({r['merge_failure_rate'] * 100:.0f}%)" + (f": {why}" if why else ""))
    else:
        lines.append("Failure rate: no merge tries in range")
    lines.append(f"Chats that died at start: {r['dead_starts']}")
    return "\n".join(lines)


def cmd_tokens(args) -> int:
    root = repo_root()
    cfg = load_config(root)
    try:
        if args.action == "line":
            print(daily_line(root, cfg, args.since or "24h", args.dir or None))
            return 0
        if args.action == "report":
            r = report(root, cfg, args.since or "7d", args.dir or None)
            print(json.dumps(r, indent=2) if args.json else format_report(r))
            return 0
        recs = scan(args.dir or transcript_dirs(root, cfg), args.since or "24h", price_table(cfg))
        rows, st = summarize(recs, args.by), stats(recs)
    except ValueError as e:
        print(f"ak tokens: {e}")
        return 2
    if args.json:
        print(json.dumps({"rows": rows, "summary": st, "estimate": True}, indent=2))
    else:
        print(format_table(rows, st) if rows else "no usage in range (costs are estimates)")
    return 0


def register(subparsers) -> None:
    p = subparsers.add_parser("tokens", help="token usage and estimated $; `report`: cost per ticket, cycle time, "
                                             "failure rate")
    p.add_argument("action", nargs="?", choices=["line", "report"],
                   help="'line': one-line daily $/merge summary; 'report': cost per ticket, cycle time, failure rate")
    p.add_argument("--since", default=None, help="24h (default; report: 7d), 7d, or a date like 2026-11-10")
    p.add_argument("--by", default="day", choices=GROUPS)
    p.add_argument("--json", action="store_true")
    p.add_argument("--dir", action="append", type=Path, help="transcript dir to read (repeatable)")
    p.set_defaults(func=cmd_tokens)
