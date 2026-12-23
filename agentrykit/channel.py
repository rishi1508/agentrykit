"""The channel: an append-only message log for the team, with @mentions.

    ak channel post "text" [--to NAME ...] [--from NAME] [--urgent]   # @names in the text count too
    echo "text" | ak channel post [...]                               # or the body on stdin (never waits > 5 s)
    ak channel read [--who NAME] [--urgent] [-n 50]                   # the latest posts (and imported ones)
    ak channel search WORDS [--who NAME] [-n 50]
    ak channel import FILE.md ... [--name NAME]                       # copy a markdown channel in, verbatim
    ak channel verify                                                 # the import's no-loss check

The cockpit's board pane opens it with m (filter by @name, search, post); the web page has /c/<project>.

Files, in the project's state dir (shared by every worktree, never in the repo):
  channel/channel.jsonl        one post per line: {id, at, from, to[], body, urgent}; only ever appended
  channel/archive-<name>.md    an imported markdown channel, byte for byte (sha256 equal to the source)
  channel/archive-<name>.jsonl its index: one entry per `## ` line, {at, from, to[], body, urgent, src, line, head}
  channel/import-report.json   bytes, lines, sha256 and entry counts, one row per archive (latest import of each)

Posts are kept whatever `channel.enabled` says; the switch turns on posting from the cockpit and the CLI and the
watcher's @mention wake: a new post that mentions a role (or @all) goes to the top chat through the watcher's
digest, at once when it is --urgent. With a separate lead (an assistant on top and a [roles.lead]), a post to
@lead or @Manager goes to the lead's own chat instead, with its own digest window, and @all to both.
Imported entries never wake anyone.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import sys
import time
from pathlib import Path

from agentrykit._ccommon import cfg_get, file_lock, state_dir

LOG = "channel.jsonl"
MENTION = re.compile(r"(?<![\w.@])@([A-Za-z][\w-]*)")
# `## 2026-10-13 01:36 IST — Acme Developer 2 → @Manager 1 @Ops 1` (the zone and the → part are optional)
HEAD = re.compile(r"^## (\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2})(?::\d{2})?(?: [A-Z]{2,5})?\s+[—–-]+\s+(.*?)"
                  r"(?:\s+(?:→|->)\s+(.*))?\s*$")
EVERYONE = {"all", "everyone", "channel", "here"}
LEAD_NAMES = {"lead", "manager"}     # the kit's lead is the team's Manager (settings.py)


class ChannelError(Exception):
    pass


def channel_dir(root: Path) -> Path:
    d = state_dir(root) / "channel"
    d.mkdir(parents=True, exist_ok=True)
    return d


def enabled(cfg: dict) -> bool:
    return bool(cfg_get(cfg, "channel.enabled", False))


def now_min() -> str:
    """Local time to the minute, like the imported headers (sortable as text)."""
    return time.strftime("%Y-%m-%dT%H:%M")


def mentions(text: str) -> list[str]:
    seen: list[str] = []
    for m in MENTION.findall(text or ""):
        if m.lower() not in (x.lower() for x in seen):
            seen.append(m)
    return seen


def default_sender(cfg: dict | None = None) -> str:
    name = os.environ.get("AGENTRYKIT_NAME")
    if name:
        return name
    role, tid = os.environ.get("AGENTRYKIT_ROLE"), os.environ.get("AGENTRYKIT_TICKET")
    if role:
        return f"{role} · {tid}" if tid else role
    return str(cfg_get(cfg or {}, "project.owner", "") or "the owner")


# ---------- write ----------

def post(root: Path, body: str, *, sender: str, to: list[str] | None = None, urgent: bool = False,
         at: str | None = None) -> dict:
    body = (body or "").strip()
    if not body:
        raise ChannelError("nothing to post")
    names = list(to or [])
    for m in mentions(body):
        if m.lower() not in (x.lower().lstrip("@") for x in names):
            names.append(m)
    e = {"id": f"{at or now_min()}-{secrets.token_hex(3)}", "at": at or now_min(), "from": sender,
         "to": [n.lstrip("@") for n in names], "body": body, "urgent": bool(urgent)}
    f = channel_dir(root) / LOG
    with file_lock(f.with_suffix(".lock")):
        with f.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(e, ensure_ascii=False) + "\n")
    return e


# ---------- read ----------

def _files(root: Path) -> list[Path]:
    d = channel_dir(root)
    return sorted(d.glob("archive-*.jsonl")) + [d / LOG]


def _parse(line: str) -> dict | None:
    try:
        e = json.loads(line)
    except ValueError:
        return None
    return e if isinstance(e, dict) else None


def _who_ok(e: dict, who: str) -> bool:
    w = who.lower().lstrip("@")
    return any(x.lower().startswith(w) for x in [e.get("from") or ""] + list(e.get("to") or []))


def _text_ok(e: dict, words: list[str]) -> bool:
    hay = " ".join([e.get("from") or "", " ".join(e.get("to") or []), e.get("body") or ""]).lower()
    return all(w in hay for w in words)


def _candidates(text: str, quick: list[str], w_low: str):
    """The lines of `text`, newest first, that hold every word of `quick` and `w_low` (any case). The text is
    lowered once and the rarest-looking (longest) word is found with rfind, so a search skips the lines
    that cannot match instead of lowering each one."""
    low = text.lower()
    need = [w for w in (*quick, w_low) if w]
    if not need or len(low) != len(text):       # nothing to screen on, or lowering moved the offsets
        for line in reversed(text.splitlines()):
            if all(w in line.lower() for w in need):
                yield line
        return
    key = max(need, key=len)
    pos = len(low)
    while (i := low.rfind(key, 0, pos)) >= 0:
        start = low.rfind("\n", 0, i) + 1
        end = low.find("\n", i)
        end = len(low) if end < 0 else end
        if all(w in low[start:end] for w in need):
            yield text[start:end]
        pos = start


def read(root: Path, *, who: str = "", q: str = "", urgent: bool = False, limit: int = 50) -> list[dict]:
    """The latest `limit` entries (oldest first) that match: `who` is a prefix of the sender or of a mention,
    `q` is words that must all appear (any case). Each file is read newest line first and stops at `limit`
    matches, and raw lines are screened as text before parsing, so a search over a big import stays fast."""
    words = [w.lower() for w in q.split()]
    quick = [w for w in words if w.isascii() and w.isalnum()]
    w_low = who.lower().lstrip("@")
    out: list[dict] = []
    for f in _files(root):
        if not f.is_file():
            continue
        mine: list[dict] = []
        for line in _candidates(f.read_text(encoding="utf-8"), quick, w_low):   # newest first: stop at `limit`
            e = _parse(line)
            if not e or (urgent and not e.get("urgent")):
                continue
            if (who and not _who_ok(e, who)) or (words and not _text_ok(e, words)):
                continue
            mine.append(e)
            if limit and len(mine) >= limit:
                break
        out += reversed(mine)               # file order again, so posts in the same minute keep theirs
    out.sort(key=lambda e: e.get("at") or "")
    return out[-limit:] if limit else out


def since(root: Path, offset: int | None) -> tuple[list[dict], int]:
    """New posts after a byte offset of channel.jsonl (the watcher's cursor). None = start at the end."""
    f = channel_dir(root) / LOG
    if not f.is_file():
        return [], 0
    size = f.stat().st_size
    if offset is None or offset > size:
        return [], size
    with f.open("rb") as fh:
        fh.seek(offset)
        data = fh.read()
    keep = data.rfind(b"\n") + 1            # a half-written last line waits for the next tick
    return [e for e in (_parse(x) for x in data[:keep].decode("utf-8", "replace").splitlines()) if e], offset + keep


def woken(cfg: dict, e: dict, roles: list[str] | None = None) -> list[str]:
    """The names in a post that wake a chat: a role of this project (the lead also as @Manager), or @all."""
    from agentrykit import roles as R
    known = {r.lower() for r in (roles if roles is not None else list((cfg.get("roles") or {})) + R.shipped())}
    known |= {R.top_role(cfg), "assistant"} | LEAD_NAMES | EVERYONE
    return [n for n in e.get("to") or [] if n.lower() in known]


def wakes(cfg: dict, names: list[str]) -> list[str]:
    """Which chats the woken `names` reach: "top" (the top chat) and/or "lead". With a separate lead (an assistant
    on top and a [roles.lead]) a post to @lead / @Manager reaches the lead's own chat, not the top chat;
    @all reaches both; any other role the top chat. Without a separate lead, everything reaches the top chat."""
    from agentrykit import roles as R
    low = {n.lower() for n in names}
    if not low:
        return []
    if not (R.top_role(cfg) == "assistant" and "lead" in (cfg.get("roles") or {})):
        return ["top"]
    out = ["top"] if low - LEAD_NAMES else []
    if low & (LEAD_NAMES | EVERYONE):
        out.append("lead")
    return out


# ---------- import ----------

def _name(path: Path, name: str | None) -> str:
    n = re.sub(r"[^a-z0-9_-]+", "-", (name or path.stem).lower()).strip("-")
    if not n:
        raise ChannelError(f"no name for {path}: pass --name")
    return n


def _sha(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_md(text: str, src: str) -> tuple[list[dict], int]:
    """Every line that starts with `## ` opens an entry (so the count equals `grep -c '^## '`). A header in the
    usual form gives at/from/to/urgent; any other `## ` line keeps the previous time and an empty sender, and its
    text stays in `head`. Returns (entries, lines before the first entry)."""
    entries: list[dict] = []
    cur: dict | None = None
    body: list[str] = []
    pre = 0
    last_at = ""

    def close():
        if cur is not None:
            cur["body"] = "\n".join(body).strip("\n")
            entries.append(cur)

    for i, line in enumerate(text.split("\n"), start=1):
        if line.startswith("## "):
            close()
            body = []
            m = HEAD.match(line)
            if m:
                last_at = f"{m.group(1)}T{m.group(2)}"
                tail = m.group(4) or ""
                urgent = bool(re.search(r"\bURGENT\b", tail))
                tail = re.sub(r"\s*\bURGENT\b", "", tail)
                to = [x.strip() for x in re.split(r"\s*@", tail) if x.strip()] if "@" in tail else \
                    ([tail.strip()] if tail.strip() else [])
                cur = {"at": last_at, "from": m.group(3).strip(), "to": to, "urgent": urgent}
            else:
                cur = {"at": last_at, "from": "", "to": [], "urgent": False}
            cur.update(src=src, line=i, head=line[3:])
        elif cur is None:
            pre += 1
        else:
            body.append(line)
    close()
    return entries, pre


def import_md(root: Path, paths: list[Path], name: str | None = None) -> list[dict]:
    """Copy each markdown channel into the state dir byte for byte, and index it. Re-importing a name replaces
    its copy and its index (a channel that grew since), so running it twice gives the same result."""
    if name and len(paths) > 1:
        raise ChannelError("--name takes one file")
    d = channel_dir(root)
    report = []
    for p in paths:
        p = Path(p).expanduser()
        if not p.is_file():
            raise ChannelError(f"{p}: no such file")
        t0 = time.monotonic()
        n = _name(p, name)
        dest = d / f"archive-{n}.md"
        tmp = dest.with_suffix(".md.tmp")
        shutil.copyfile(p, tmp)
        src_sha, copy_sha = _sha(p), _sha(tmp)
        if src_sha != copy_sha:
            tmp.unlink()
            raise ChannelError(f"{p} changed while it was copied; run the import again")
        raw = tmp.read_bytes()
        text = raw.decode("utf-8", "replace")
        entries, pre = parse_md(text, dest.name)
        idx = d / f"archive-{n}.jsonl"
        itmp = idx.with_suffix(".jsonl.tmp")
        with itmp.open("w", encoding="utf-8") as fh:
            for e in entries:
                fh.write(json.dumps(e, ensure_ascii=False) + "\n")
        os.replace(tmp, dest)
        os.replace(itmp, idx)
        headers = sum(1 for x in text.split("\n") if x.startswith("## "))
        report.append({"source": str(p), "archive": dest.name, "bytes": len(raw), "lines": raw.count(b"\n"),
                       "sha256": src_sha, "archive_sha256": copy_sha, "headers": headers, "entries": len(entries),
                       "parsed_headers": sum(1 for e in entries if e["from"]), "preamble_lines": pre,
                       "seconds": round(time.monotonic() - t0, 2)})
    rep = d / "import-report.json"
    rows = json.loads(rep.read_text()) if rep.is_file() else []
    mine = {r["archive"] for r in report}
    rows = [r for r in rows if r.get("archive") not in mine] + report   # one row per archive, so verify checks every import
    rtmp = rep.with_suffix(".json.tmp")
    rtmp.write_text(json.dumps(rows, indent=1) + "\n")
    os.replace(rtmp, rep)
    return report


def verify(root: Path) -> list[dict]:
    """For each archive: does the copy still match its source, and is there one index entry per `## ` line?"""
    d = channel_dir(root)
    rep = d / "import-report.json"
    rows = json.loads(rep.read_text()) if rep.is_file() else []
    out = []
    for r in rows:
        arch = d / r["archive"]
        src = Path(r["source"])
        idx = arch.with_suffix(".jsonl")
        n = sum(1 for _ in idx.open(encoding="utf-8")) if idx.is_file() else -1
        a_sha = _sha(arch) if arch.is_file() else ""
        s_sha = _sha(src) if src.is_file() else ""
        out.append({"archive": r["archive"], "archive_sha256": a_sha, "source_sha256": s_sha or "(source gone)",
                    "sha_equal": a_sha == r["sha256"] and (not s_sha or s_sha == a_sha),
                    "headers": r["headers"], "entries": n, "count_equal": n == r["headers"]})
    return out


# ---------- show ----------

def one_line(e: dict, width: int = 200) -> str:
    from agentrykit import term
    to = " ".join("@" + x for x in e.get("to") or [])
    first = next((x for x in (e.get("body") or "").splitlines() if x.strip()), "")
    s = f"{(e.get('at') or '')[5:16].replace('T', ' ')} {'!! ' if e.get('urgent') else ''}{e.get('from') or e.get('head') or '?'}" \
        f"{' → ' + to if to else ''}: {first}"
    return term.clip(" ".join(term.clean(s).split()), width)


def full(e: dict) -> str:
    to = " ".join("@" + x for x in e.get("to") or [])
    head = f"{e.get('at', '').replace('T', ' ')} — {e.get('from') or e.get('head') or '?'}{' → ' + to if to else ''}" \
           f"{'  URGENT' if e.get('urgent') else ''}"
    return head + "\n" + (e.get("body") or "")


# ---------- the cockpit screen (board pane: c) ----------

FOOT = "↑↓ · / search · @ filter · u urgent · p post · x clear · i import · v verify · w web · ? · q back"


class View:
    """The channel screen's state and keys, apart from the terminal so tests drive it.
    key() returns "quit", or "search" / "filter" / "post" / "web" for the caller to prompt."""

    KEYS = {"j": "down", "k": "up", "\x1b[B": "down", "\x1b[A": "up", "\x1b[5~": "pgup", "\x1b[6~": "pgdn",
            "/": "search", "@": "filter", "u": "urgent", "p": "post", "x": "clear", "w": "web", "i": "import", "v": "verify",
            "?": "help", "q": "quit", "\x1b": "quit", "\x03": "quit"}

    def __init__(self, root: Path, size=None, colour: bool = False):
        self.root = root
        self.size = size or (lambda: tuple(shutil.get_terminal_size((80, 24))))
        self.colour = colour
        self.q = ""
        self.who = ""
        self.urgent = False
        self.back = 0          # lines scrolled up from the newest
        self.help = False
        self.msg = ""
        self.rows: list[dict] = []
        self.refresh()

    def refresh(self) -> None:
        self.rows = read(self.root, who=self.who, q=self.q, urgent=self.urgent, limit=500)

    def key(self, k: str) -> str | None:
        what = self.KEYS.get(k)
        h = self.size()[1]
        if self.help and what:
            self.help = False
            return None
        if what in ("up", "down", "pgup", "pgdn"):
            step = {"up": 1, "down": -1, "pgup": h - 3, "pgdn": -(h - 3)}[what]
            self.back = max(0, min(max(0, len(self.rows) - 1), self.back + step))
        elif what == "urgent":
            self.urgent = not self.urgent
            self.back = 0
            self.refresh()
        elif what == "clear":
            self.q, self.who, self.urgent, self.back = "", "", False, 0
            self.refresh()
        elif what == "help":
            self.help = True
        elif what in ("search", "filter", "post", "web", "import", "verify", "quit"):
            return what
        return None

    def set(self, *, q: str | None = None, who: str | None = None) -> None:
        if q is not None:
            self.q = q.strip()
        if who is not None:
            self.who = who.strip().lstrip("@")
        self.back = 0
        self.refresh()

    def lines(self) -> list[str]:
        from agentrykit import term
        w, h = self.size()
        if self.help:
            return [term.clip(x, w) for x in [
                "Channel keys", "  ↑ ↓  scroll (also j k, PgUp PgDn)", "  /  search words", "  @  only posts from or to a name",
                "  u  urgent only", "  p  post (then: urgent? y/N)", "  x  clear search and filters",
                "  i  import a markdown channel (verbatim copy + index)",
                "  v  verify the imports (sha256 and entry counts)", "  w  web page link (starts it)", "  q  back to the board", "", "!! = urgent", "", "any key: back"]][:h]
        f = [x for x in (f"search “{self.q}”" if self.q else "", f"@{self.who}" if self.who else "",
                         "urgent" if self.urgent else "") if x]
        head = term.paint(term.clip(f"Channel · {len(self.rows)} shown" + (" · " + " · ".join(f) if f else ""), w),
                          term.DIM if not f else term.LOUD, self.colour)
        room = max(1, h - 2 - (1 if self.msg else 0))
        end = len(self.rows) - self.back
        body = []
        for e in self.rows[max(0, end - room):end]:
            s = one_line(e, w)
            body.append(term.paint(s, term.LOUD, self.colour) if e.get("urgent") else s)
        if not self.rows:
            body = [term.clip("No posts" + (" match." if f else " yet. p posts one."), w)]
        out = [head] + body
        if self.msg:
            out.append(term.clip(self.msg, w))
        return out[:h - 1] + [term.paint(term.clip(FOOT, w), term.DIM, self.colour)]


def open_screen(root: Path, out=None) -> int:
    """The channel in this terminal until q (from the board pane's m key)."""
    from agentrykit import board as B
    from agentrykit import boardpane as BP
    from agentrykit import term
    out = out or sys.stdout
    cfg = B.kit_config(root)
    view = View(root, colour=term.colour_on(out))
    with BP._Keys(out) as keys:
        while True:
            view.refresh()
            out.write(BP.draw(view.lines()))
            out.flush()
            act = view.key(keys.read(5))
            if act == "quit":
                return 0
            if not act:
                continue
            with keys.cooked():
                try:
                    view.msg = _prompt(root, cfg, view, act)
                except (KeyboardInterrupt, EOFError):
                    view.msg = ""


def _prompt(root: Path, cfg: dict, view: View, act: str) -> str:
    if act == "search":
        view.set(q=input("Search (words, empty = all): "))
        return ""
    if act == "filter":
        view.set(who=input("Only posts from or to (@name, empty = all): "))
        return ""
    if act == "web":
        from agentrykit import registry as R, web
        info = web.running()
        if not info:
            try:
                info = web.start()
            except (web.WebError, R.RegistryError, OSError) as e:
                return f"The web page did not start: {e}"
        key = next((p.key for p in R.load() if Path(p.root) == Path(root)), "")
        link = web.url(info)
        return (link.replace("/#", f"/c/{key}#", 1) if "#" in link else link + f"c/{key}") if key else link
    if act == "import":
        path = input("Markdown channel file to import (empty = cancel): ").strip()
        if not path:
            return ""
        name = input("Archive name (empty = the file's name): ").strip() or None
        try:
            r = import_md(root, [Path(path)], name)[0]
        except ChannelError as e:
            return str(e)
        view.refresh()
        return f"imported {r['archive']}: {r['entries']} entries, {r['bytes']} bytes, {r['seconds']}s"
    if act == "verify":
        rows = verify(root)
        if not rows:
            return "nothing imported"
        return " · ".join(f"{r['archive']}: sha {'ok' if r['sha_equal'] else 'DIFFERENT'}, "
                          f"{r['entries']}/{r['headers']} {'ok' if r['count_equal'] else 'DIFFERENT'}" for r in rows)
    if act == "post":
        if not enabled(cfg):
            return "The channel is off: s settings → channel.enabled = true"
        body = input("Post (@name mentions; empty = cancel): ")
        if not body.strip():
            return ""
        urgent = input("Urgent? y/N: ").strip().lower().startswith("y")
        e = post(root, body, sender=default_sender(cfg), urgent=urgent)
        return f"posted{' (urgent)' if urgent else ''}" + (f" to @{' @'.join(e['to'])}" if e["to"] else "")
    return ""


# ---------- CLI ----------

STDIN_WAIT = 5.0


def read_body(words: list[str], stream=None, wait: float | None = None) -> str:
    """The post's body: the words when given, else stdin. Never blocks: a terminal gives "", and a pipe or file
    is read for at most `wait` seconds (an open stdin nobody writes to once hung two chats for 2 h)."""
    if words:
        return " ".join(words)
    stream = sys.stdin if stream is None else stream
    wait = STDIN_WAIT if wait is None else wait
    try:
        if stream is None or stream.isatty():
            return ""
        fd = stream.fileno()
    except (AttributeError, OSError, ValueError):
        return ""
    import select
    end, chunks = time.monotonic() + wait, []
    while True:
        left = end - time.monotonic()
        if left <= 0 or not select.select([fd], [], [], left)[0]:
            break                                   # no writer, or one that never closes: take what came
        b = os.read(fd, 65536)
        if not b:
            break                                   # EOF
        chunks.append(b)
    return b"".join(chunks).decode("utf-8", "replace")


def _cmd(a) -> int:
    from agentrykit import board as B
    root = B.project_root()
    cfg = B.kit_config(root)
    try:
        if a.action == "post":
            if not enabled(cfg):
                print("ak channel: the channel is off; turn it on with `ak config set channel.enabled true` "
                      "(or s in the cockpit)", file=sys.stderr)
                return 2
            body = read_body(a.words)
            if not body.strip():
                print('ak channel: empty post; give the text as an argument (ak channel post "text @name") '
                      'or on stdin', file=sys.stderr)
                return 2
            e = post(root, body, sender=a.sender or default_sender(cfg), to=a.to or [], urgent=a.urgent)
            print(f"posted {e['id']}" + (f" to @{' @'.join(e['to'])}" if e["to"] else ""))
        elif a.action in ("read", "search"):
            rows = read(root, who=a.who or "", q=" ".join(a.words) if a.action == "search" else "",
                        urgent=a.urgent, limit=a.n)
            for e in rows:
                print(full(e) if a.full else one_line(e))
                if a.full:
                    print()
            if not rows:
                print("(nothing)")
        elif a.action == "import":
            if not a.words:
                print("ak channel import: name one or more markdown files", file=sys.stderr)
                return 2
            for r in import_md(root, [Path(x) for x in a.words], a.name):
                print(f"{r['source']} → {r['archive']}: {r['bytes']} bytes, {r['lines']} lines, "
                      f"{r['entries']} entries ({r['headers']} `## ` lines), sha256 {r['sha256'][:16]}…, {r['seconds']}s")
        elif a.action == "verify":
            rows = verify(root)
            bad = [r for r in rows if not (r["sha_equal"] and r["count_equal"])]
            for r in rows:
                print(f"{r['archive']}: sha256 {'equal' if r['sha_equal'] else 'DIFFERENT'}, "
                      f"entries {r['entries']}/{r['headers']} {'equal' if r['count_equal'] else 'DIFFERENT'}")
            if not rows:
                print("nothing imported")
            return 1 if bad else 0
    except ChannelError as e:
        print(f"ak channel: {e}", file=sys.stderr)
        return 2
    return 0


def register(sub) -> None:
    p = sub.add_parser("channel", help="the team's message log: post, read, search, import (the cockpit's m key)")
    p.add_argument("action", choices=("post", "read", "search", "import", "verify"))
    p.add_argument("words", nargs="*")
    p.add_argument("--to", action="append", help="mention a name (repeatable; @names in the text count too)")
    p.add_argument("--from", dest="sender", default="")
    p.add_argument("--urgent", action="store_true", help="post: wake the top chat at once; read: urgent only")
    p.add_argument("--who", default="", help="only posts from or to this name")
    p.add_argument("-n", type=int, default=50, help="how many (latest last)")
    p.add_argument("--full", action="store_true", help="whole posts, not one line each")
    p.add_argument("--name", default="", help="import: the archive's name (default: the file's name)")
    p.set_defaults(func=_cmd, words_after_options=True)
