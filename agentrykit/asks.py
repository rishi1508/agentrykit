"""An answer to Home, or a need of a project, never stays unseen in a project's own chat.

- Messages from Home (`ak projects say`) to a top chat carry a number, `#12`. It counts as answered only when an
  answer came back for that number; after ANSWER_MIN without one, Home is told.
- When a top chat (assistant, lead) ends a turn, `turn_over` looks at its final text. A message from Home it read
  and did not answer with `ak home say`: the whole final text goes to Home, marked "auto". The same when the text
  says something is needed from the owner or Home: a line `NEEDS: <who> | <what> | <until when>`, or, as a safety
  net, one of the usual phrases. Claude Code's Stop hook calls it (`stop_main`); the ticker calls it as well
  (`scan`), for chats that started before the hook existed. Both may see the same turn: the second finds nothing to do.
- needs.json is the list of open needs, across projects. Home is reminded of them until they are closed
  (`ak home needs close <n>`), and SLACK_MIN before one runs out the owner gets it on Slack.

Everything here only writes files: what goes to Home is put in its queue, which the ticker types within seconds.
Run as `python3 -I asks.py stop` (guard.stop_command): the kit is put on the path from this file's place.
"""
from __future__ import annotations

import datetime as _dt
import difflib
import hashlib
import json
import os
import re
import sys
from pathlib import Path

ROLES = ("assistant", "lead")
ANSWER_MIN = 15             # a message from Home without an answer for this long is told to Home
REMIND_MIN = 60             # Home hears of the needs still open this often
SLACK_MIN = 60              # this long before a need runs out the owner gets it on Slack
PART = 4000                 # characters of a final text per message: tmux refuses a much longer line
KEEP = 300                  # answered messages and closed needs kept
GUESSES = 3                 # open needs per project that were only guessed from a chat's words
FRESH_MIN = 60              # a chat first looked at (the ticker started): an end of turn older than this is history
TAIL = (1 << 18, 1 << 22, 1 << 26)      # bytes of a transcript read, more only when the turn's start is not in it


# ---------------------------------------------------------------- the two files
def home_dir() -> Path:
    from agentrykit import projects
    return projects.home_dir()


def _load(name: str, key: str) -> dict:
    try:
        d = json.loads((home_dir() / name).read_text())
    except (OSError, ValueError):
        d = None
    d = d if isinstance(d, dict) else {}
    rows = d.get(key)
    out = {"next": int(d.get("next") or 1), key: [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []}
    if isinstance(d.get("sent"), list):
        out["sent"] = d["sent"][-KEEP:]      # needs.json: final texts sent to Home without a new need
    return out


def _save(name: str, key: str, d: dict, is_open) -> None:
    from agentrykit import util
    done = [r for r in d[key] if not is_open(r)][-KEEP:]
    d[key] = [r for r in d[key] if is_open(r) or r in done]
    util.atomic_write(home_dir() / name, json.dumps(d, ensure_ascii=False, indent=1) + "\n", mode=0o600)


class _Store:
    """Both files, locked together, written back on a clean exit."""

    def __enter__(self):
        from agentrykit import util
        home_dir().mkdir(parents=True, exist_ok=True)
        self._lock = util.file_lock(home_dir() / "asks.lock")
        self._lock.__enter__()
        self.a, self.n = _load("asks.json", "asks"), _load("needs.json", "needs")
        self._was = json.dumps([self.a, self.n])
        return self

    def __exit__(self, et, ev, tb):
        try:
            if et is None and json.dumps([self.a, self.n]) != self._was:
                _save("asks.json", "asks", self.a, lambda r: not r.get("answered_at"))
                _save("needs.json", "needs", self.n, lambda r: r.get("state") == "open")
        finally:
            self._lock.__exit__(et, ev, tb)


def _now() -> _dt.datetime:
    return _dt.datetime.now().astimezone()


def _iso(t: _dt.datetime) -> str:
    return t.isoformat(timespec="seconds")


def _time(s) -> _dt.datetime | None:
    try:
        t = _dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.astimezone()


def _age(iso: str, now: _dt.datetime) -> float:
    """Minutes since `iso`, the time the machine slept not counted."""
    from agentrykit.sleepclock import awake
    t = _time(iso)
    return awake(t.timestamp(), now.timestamp()) / 60 if t else 0.0


def tell_home(by: str, text: str, now: _dt.datetime | None = None) -> None:
    """Put a message in Home's queue; the ticker types it (never here: a hook has seconds, typing may take longer)."""
    from agentrykit import home as H
    from agentrykit import util
    box = home_dir() / "outbox" / H.OUTBOX_KEY
    box.mkdir(parents=True, exist_ok=True)
    with util.file_lock(box / ".lock"):
        with (box / H.OUTBOX_ROLE).open("a") as fh:
            fh.write(json.dumps({"at": _iso(now or _now()), "by": by, "text": text}, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------- messages from Home
def ask(key: str, name: str, role: str, text: str) -> int:
    """Number a message Home sends to a project's top chat."""
    with _Store() as s:
        n = s.a["next"]
        s.a["next"] = n + 1
        s.a["asks"].append({"n": n, "key": key, "project": name, "role": role, "at": _iso(_now()), "text": text[:300]})
    return n


def unask(n: int) -> None:
    """The message did not go out after all."""
    with _Store() as s:
        s.a["asks"] = [a for a in s.a["asks"] if a["n"] != n]


def tagged(n: int, text: str) -> str:
    return f'#{n} {text} (Answer with: ak home say "#{n} ...")'


def _answer(a: dict, how: str, now: _dt.datetime) -> None:
    a["answered_at"], a["how"] = _iso(now), how


def said(key: str, text: str, now: _dt.datetime | None = None) -> None:
    """A project's chat ran `ak home say`: the numbers it opens with are answered, its NEEDS lines go on the list."""
    now = now or _now()
    ns = {int(x) for x in re.findall(r"#(\d+)\b", text[:60])}
    found = needs_lines(text)
    if not key or not (ns or found):
        return
    with _Store() as s:
        for a in s.a["asks"]:
            if a["n"] in ns and a["key"] == key and not a.get("answered_at"):
                _answer(a, "said", now)
        for who, what, until in found:
            _add(s, key, _name(key), who, what, until, "", now)


def unanswered() -> list[dict]:
    return [a for a in _load("asks.json", "asks")["asks"] if not a.get("answered_at")]


# ---------------------------------------------------------------- what a final text asks for
_LINE = re.compile(r"^[\s>*_`#-]*NEEDS\s*:[\s*_`]*([^|\n]+)\|([^|\n]+)(?:\|([^|\n]*))?$", re.M)
_NOBODY = re.compile(r"\W*(nobody|no one|nothing|none|no|-|n/a)?\W*", re.I)


def _bare(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip(" *_`")


def needs_lines(text: str) -> list[tuple[str, str, str]]:
    """The (who, what, until) of each `NEEDS: <who> | <what exactly> | <until when>` line."""
    rows = [(_bare(a), _bare(b), _bare(c)) for a, b, c in _LINE.findall(text)]
    return [r for r in rows if not _NOBODY.fullmatch(r[0]) and not _NOBODY.fullmatch(r[1])]


def _people() -> str:
    from agentrykit import home as H
    names = {"the owner", "owner", H.assistant_name(), H.owner_name(), H.owner_name().split()[0]}
    return "|".join(sorted((re.escape(x) for x in names - {"the"} if x), key=len, reverse=True))


def phrase(text: str) -> str:
    """Safety net for a chat that forgot its NEEDS line: the sentence that asks a person for something, else ""."""
    return (_asking(text) or [""])[0]


def _sentences(text: str) -> list[str]:
    plain = re.sub(r"```.*?(?:```|\Z)", " ", text, flags=re.S)
    return [_bare(x) for x in re.split(r"(?<=[.?!])\s+|\n+", plain) if _bare(x)]


def _asking(text: str) -> list[str]:
    who = _people()
    ask_ = re.compile(rf"\bneeded from (?:you|{who})\b|\bwait(?:ing|s)? (?:on|for|until) (?:you|{who})\b|\bneeds? (?:you|{who})\b"
                      rf"|\b(?:{who}) (?:must|needs? to|has to|should|please)\b|\byou(?:'ll)? (?:must|need to|have to)\b"
                      r"|\bplease (?:sign|log|open|confirm|approve|decide|choose|pick|reconnect|tell|send|check|reply|answer)\b"
                      rf"|\b(?:your|{who}'s) (?:go|go-ahead|yes|ok|okay|decision|approval|answer|call|pick|choice|sign-?in)\b"
                      rf"|\bonce (?:you|{who})(?:'ve| have| has)?\b|\bI need (?:you|your|{who})\b"
                      r"|\blet me know (?:if|whether|which|when)\b", re.I)
    no = re.compile(r"\b(?:nothing|nobody|no one|none|no longer|doesn't need|don't need|does not need|do not need)\b", re.I)
    parts = _sentences(text)
    out = [" ".join(parts[i:i + 2]) if p.endswith(":") else p      # "Waiting on you:" says nothing alone
           for i, p in enumerate(parts) if ask_.search(p) and not no.search(p)]
    return out + [p for p in parts[-1:] if p.endswith("?") and p not in out]


def _nothing_needed(text: str) -> bool:
    """Does the text itself say that nothing is needed? Not "nothing else", "nothing until 18:00", "nothing but"."""
    says = re.compile(rf"(?:nothing|no one|nobody)(?: new| here)? (?:needs|(?:is )?needed (?:from|by)) (?:you|{_people()})\b"
                      r"|(?:nothing|no action)(?: is)? needed(?: here| now)?(?=\W*$)"
                      rf"|(?:there(?:'s| is) )?nothing(?: here| new| left)?(?: for (?:you|{_people()}))? to do(?: here| now)?(?=\W*$)"
                      rf"|(?:\w[^,]{{0,20}}, )?nothing to do(?: for (?:you|{_people()}))?(?: here| now)?(?=\W*$)", re.I)
    limits = re.compile(r"\b(?:until|till|before|except|unless|but|besides|apart|other than|only|yet)\b", re.I)
    return any(says.match(p) and not limits.search(p) for p in _sentences(text))


def _only_waits(sentence: str, now: _dt.datetime) -> bool:
    """Something waits, without a request to anybody and without a time: all that "nothing needs you" can cover."""
    later = (re.search(r"\b(?:after|not before)\b", sentence, re.I)       # it starts then, it does not run out then
             and not re.search(r"\bby\b", sentence, re.I))
    return bool(re.search(r"\bwait(?:s|ing)?\b", sentence, re.I)) and (later or not until_time(sentence, now)) and not re.search(
        r"\?|\bplease\b|\bI need\b|\b(?:must|should|has to|have to|needs? to)\b", sentence, re.I)


_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")


def until_time(text: str, now: _dt.datetime) -> str:
    """ "07:00", "tomorrow 9:30", "24 Dec 07:00", "Fri", "2026-12-24 07:00", "tonight", "now" -> ISO; "" = no time in it.
    A day without an hour is 18:00 (tonight: 22:00); an hour alone is its next one."""
    t = text.lower()
    clock = re.search(r"\b([01]?\d|2[0-3])[:.]([0-5]\d)\b", re.sub(r"\d{4}-\d\d-\d\d", " ", t))
    hh, mm = (int(clock[1]), int(clock[2])) if clock else (22 if "tonight" in t else 18, 0)
    day = None
    iso = re.search(r"\b(\d{4})-(\d\d)-(\d\d)\b", t)
    dm = re.search(rf"\b(\d{{1,2}})\.? ({'|'.join(_MONTHS)})", t)
    wd = re.search(rf"\b({'|'.join(_DAYS)})(?:day|sday|nesday|rsday|urday)?\b", t)
    try:
        if iso:
            day = _dt.date(int(iso[1]), int(iso[2]), int(iso[3]))
        elif dm:
            day = _dt.date(now.year, _MONTHS.index(dm[2]) + 1, int(dm[1]))
            if (now.date() - day).days > 180:
                day = day.replace(year=now.year + 1)
    except ValueError:
        return ""
    if day is None and "tomorrow" in t:
        day = now.date() + _dt.timedelta(days=1)
    elif day is None and re.search(r"\b(today|tonight)\b", t):
        day = now.date()
    elif day is None and wd:
        day = now.date() + _dt.timedelta(days=(_DAYS.index(wd[1]) - now.weekday()) % 7)
    if day is None and re.search(r"\b(now|asap|at once|immediately)\b", t):
        return _iso(now + _dt.timedelta(minutes=SLACK_MIN))
    if day is None and not clock:
        return ""
    at = _dt.datetime.combine(day or now.date(), _dt.time(hh, mm)).astimezone()
    if day is None and at <= now:
        at = _dt.datetime.combine(now.date() + _dt.timedelta(days=1), _dt.time(hh, mm)).astimezone()
    return _iso(at)


# ---------------------------------------------------------------- the list of needs
def open_needs() -> list[dict]:
    """The needs still open: the one that runs out first, first."""
    rows = [n for n in _load("needs.json", "needs")["needs"] if n.get("state") == "open"]
    return sorted(rows, key=lambda n: (not n.get("due"), n.get("due") or n.get("at", "")))


def _like(a: str, b: str) -> bool:
    a, b = a.lower(), b.lower()
    return a == b or difflib.SequenceMatcher(None, a, b).ratio() > 0.8


def _subject(text: str) -> set[str]:
    words = re.findall(r"[\w.-]*\w", text.lower())
    return {w for w in words if (len(w) > 3 or re.search(r"\d", w)) and w not in _FILLER}


_FILLER = set("still waiting waits wait needs need needed please your yours answer once have been that this with from "
              "when before after will would should until again they them then only just what which more".split())


def _known(a: str, b: str) -> bool:
    """Do two guessed sentences speak of the same thing? A chat words its open question anew in every turn."""
    x, y = _subject(a), _subject(b)
    return _like(a, b) or bool(x and y) and len(x & y) > min(len(x), len(y)) / 2


_TICKET = re.compile(r"\b[A-Z][A-Z0-9]*-\d+\b")


def _repeats(sentence: str, text: str, mine: list[dict]) -> dict | None:
    """The open need that a "still waits ..." in `text` speaks of: they share two words, or one and a ticket named in
    the text. None when no need, or more than one, fits equally well."""
    if not re.search(r"\bstill (?:wait(?:s|ing)?|needs?)\b", sentence, re.I):
        return None
    people = set(re.findall(r"\w+", _people().lower())) | {"through", "assistant"}
    best: list[tuple[int, dict]] = []
    for n in mine:
        named, its = set(_TICKET.findall(sentence)), set(_TICKET.findall(n["what"]))
        shared = len((_subject(sentence) & _subject(n["what"])) - people)
        if n["state"] == "open" and not (named and its and not named & its) and (
                shared > 1 or shared and its & set(_TICKET.findall(text))):
            best.append((shared, n))
    best.sort(key=lambda x: -x[0])
    return best[0][1] if best and (len(best) == 1 or best[0][0] > best[1][0]) else None


def _add(s: _Store, key: str, name: str, who: str, what: str, until: str, src: str, now: _dt.datetime,
         guess: bool = False) -> dict | None:
    """Put a need on the list; None when it is there already (its time is brought up to date). `src`: the final text
    it came from, so the same text looked at again never opens a closed need again. Of guesses (from a phrase, no
    NEEDS line) a project keeps the newest GUESSES."""
    mine = [n for n in s.n["needs"] if n["key"] == key]
    if src and any(n.get("src") == src and n["what"] == what for n in mine):
        return None
    for n in mine:
        if n["state"] == "open" and (_known if guess else _like)(n["what"], what):
            n["src"] = src or n.get("src", "")
            if until and until != n.get("until"):
                n.update(until=until, due=until_time(until, now), slacked="")
            return None
    if guess:
        for n in [n for n in mine if n["state"] == "open" and n.get("guess")][:-(GUESSES - 1)]:
            n.update(state="closed", closed_at=_iso(now), closed_by="newer guesses of the same chat")
    row = {"n": s.n["next"], "key": key, "project": name, "who": who, "what": what, "until": until,
           "due": until_time(until, now), "state": "open", "at": _iso(now), "reminded": _iso(now), "src": src}
    if guess:
        row["guess"] = True
    s.n["next"] += 1
    s.n["needs"].append(row)
    return row


def close(n: int, by: str, key: str = "", now: _dt.datetime | None = None) -> dict:
    """Close need `n`. `key`: the project whose chat asks; it may close only its own."""
    with _Store() as s:
        row = next((x for x in s.n["needs"] if x["n"] == n), None)
        if row is None:
            raise ValueError(f"there is no need {n} (`ak home needs` lists them)")
        if key and row["key"] != key:
            raise ValueError(f"need {n} is {row['project']}'s, not this project's")
        if row["state"] == "open":
            row.update(state="closed", closed_at=_iso(now or _now()), closed_by=by)
        return dict(row)


def line(n: dict) -> str:
    until = f", until {n['until']}" if n.get("until") and not _NOBODY.fullmatch(n["until"]) else ""
    return f"{n['n']}. {n['project']} needs {n['who']}: {n['what']}{until}"


# ---------------------------------------------------------------- the end of a turn
def _records(f: Path, size: int) -> list[dict]:
    with open(f, "rb") as fh:
        end = fh.seek(0, 2)
        fh.seek(max(0, end - size))
        lines = fh.read().split(b"\n")[1 if end > size else 0:]
    out = []
    for ln in lines:
        try:
            o = json.loads(ln)
        except ValueError:
            continue
        if isinstance(o, dict) and not o.get("isSidechain"):
            out.append(o)
    return out


def _blocks_text(c) -> str:
    return c if isinstance(c, str) else "\n".join(
        b["text"] for b in c if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)) \
        if isinstance(c, list) else ""


def _incoming(o: dict) -> str:
    """What a person or the kit typed, from one transcript record: a prompt, or one queued while a turn ran."""
    if o.get("type") == "user" and not o.get("isMeta"):
        return _blocks_text((o.get("message") or {}).get("content"))
    at = o.get("attachment")
    return _blocks_text(at.get("prompt")) if isinstance(at, dict) and at.get("type") == "queued_command" else ""


def read_turn(f: Path, waiting: set[int]) -> dict:
    """{began, final, over, seen} of the chat's last turn. `seen`: number -> when the chat got that message, for the
    numbers in `waiting`; they may be from an earlier turn. More of the file is read while one of them is missing."""
    out = {"began": "", "final": "", "over": False, "seen": {}}
    for size in TAIL:
        began = final = ""
        over, seen = False, {}
        for o in _records(f, size):
            text = _incoming(o)
            if text.strip():
                if o.get("type") == "user":
                    began, over, final = str(o.get("timestamp") or ""), False, ""
                for m in re.finditer(r"\[[^\]\n]{1,60}\] #(\d+) ", text):
                    if int(m[1]) in waiting:
                        seen[int(m[1])] = str(o.get("timestamp") or began)
            elif o.get("type") == "assistant":
                m = o.get("message") or {}
                t = _blocks_text(m.get("content"))
                final, over = t or final, m.get("stop_reason") in ("end_turn", "stop_sequence")
        out = {"began": began, "final": final if over else "", "over": over, "seen": seen}
        if began and waiting <= set(seen) or f.stat().st_size <= size:
            break
    return out


def _said_since(key: str, since: str) -> bool:
    """Did a top chat of the project run `ak home say` since then? (home-say.jsonl names the project of each)."""
    t0 = _time(since)
    if t0 is None:
        return False
    try:
        lines = (home_dir() / "logs" / "home-say.jsonl").read_text().splitlines()[-400:]
    except OSError:
        return False
    for ln in reversed(lines):
        try:
            e = json.loads(ln)
        except ValueError:
            continue
        t = _time(e.get("at"))
        if e.get("verb") == "say" and e.get("key") == key and t and t >= t0.replace(microsecond=0):
            return True
    return False


def _name(key: str) -> str:
    from agentrykit import registry as R
    try:
        return next((p.name for p in R.load() if p.key == key), key)
    except R.RegistryError:
        return key


def turn_over(key: str, role: str, f: Path, final: str = "", now: _dt.datetime | None = None,
              began: str = "") -> list[str]:
    """A top chat's turn is over: send Home what it should have been told and was not. Returns what was done.
    `final`: the turn's last text when the caller has it (the Stop hook), else the transcript's."""
    now = now or _now()
    waiting = {a["n"] for a in unanswered() if a["key"] == key and a["role"] == role}
    turn = read_turn(f, waiting)
    if not final and not turn["over"]:
        return []
    final = (final or turn["final"]).strip()
    if not final:
        return []
    name, did = _name(key), []
    src = hashlib.sha256(f"{turn['began']}\n{final}".encode()).hexdigest()[:16]
    with _Store() as s:
        mine = [a for a in s.a["asks"] if a["n"] in turn["seen"] and a["key"] == key and not a.get("answered_at")]
        late = []
        for a in mine:
            # said without the number, after this message came in: that was its answer, unless it named another one
            if _said_since(key, turn["seen"][a["n"]]) and not any(
                    x.get("how") == "said" and x["key"] == key and (x["answered_at"] >= a["at"]) for x in s.a["asks"]):
                _answer(a, "said without its number", now)
            else:
                late.append(a)
        told = _said_since(key, turn["began"])
        rows = [r for r in (_add(s, key, name, *x, src, now) for x in needs_lines(final)) if r]
        note = ""               # it goes to Home, but as no new need
        sent = s.n.setdefault("sent", [])
        if not needs_lines(final) and not told and src not in sent:
            asked = _asking(final)
            if asked and _nothing_needed(final):
                asked = [p for p in asked if not _only_waits(p, now)]
                note = "" if asked else "it says that nothing is needed, so no new need"
            old = {p: _repeats(p, final, [n for n in s.n["needs"] if n["key"] == key]) for p in asked}
            new = [p for p in asked if not old[p]]
            if new:
                rows += [r for r in [_add(s, key, name, "you", new[0][:300], "", src, now, guess=True)] if r]
            elif asked:
                note = f"already on your list as need {', '.join(str(n) for n in sorted({n['n'] for n in old.values()}))}"
        if not late and (told or not rows and not note):
            return did
        if not rows:
            sent.append(src)
        tags = "".join(f"#{a['n']} " for a in late)
        why = ("its chat ended the turn without telling you" if late else
               "something waits" if note else "it needs something and did not tell you")
        nums = f"; on your list as need {', '.join(str(r['n']) for r in rows)}" if rows else f"; {note}" if note else ""
        parts = [final[i:i + PART] for i in range(0, len(final), PART)]
        for i, part in enumerate(parts, 1):
            of = f" {i}/{len(parts)}" if len(parts) > 1 else ""
            tell_home(name, f"{tags}(auto{of}: {why}{nums}) {part}" if i == 1 else f"{tags}(auto{of}) {part}", now)
        for a in late:
            _answer(a, "auto", now)
        did.append(f"{name}: sent Home the end of its turn ({'answer to ' + tags.strip() if late else 'no new need' if note else 'a need'})")
    return did


def origin() -> tuple[str, str]:
    """(project key, role) of the top chat this process runs in; ("", role) elsewhere."""
    role = os.environ.get("AGENTRYKIT_ROLE", "")
    if role not in ROLES or os.environ.get("AGENTRYKIT_TICKET"):
        return "", role
    if os.environ.get("AGENTRYKIT_ROOT"):
        from agentrykit import util
        return util.project_id(Path(os.environ["AGENTRYKIT_ROOT"])), role
    return Path(os.environ.get("AGENTRYKIT_STATE_DIR", "")).name, role


def stop_main(raw: str) -> int:
    """Claude Code's Stop hook. Never holds a chat back: whatever goes wrong here, the ticker looks again."""
    key, role = origin()
    if key:
        p = json.loads(raw)
        turn_over(key, role, Path(p["transcript_path"]), str(p.get("last_assistant_message") or ""))
    return 0


# ---------------------------------------------------------------- the ticker's part
_seen: dict[str, tuple] = {}         # transcript -> (size, mtime) at the last look


def scan(now: _dt.datetime | None = None) -> list[str]:
    """Look at every project's top chats whose transcript changed: chats without the hook, or whose hook failed."""
    from agentrykit import board as B
    from agentrykit import registry as R
    from agentrykit import share
    did: list[str] = []
    for p in R.load():
        if p.missing:
            continue
        cfg = B.kit_config(p.root)
        state = B.kit_state_dir(p.root, cfg)
        for role in ROLES:
            if not share.chat_file(state, role).is_file():
                continue
            sid, dirs, _ = share._chat_dirs(state, cfg, role, "", dict(os.environ))
            files = [x for x in (share.transcript(d, p.root, sid) for d in dict.fromkeys(dirs)) if x.is_file()]
            if not files:
                continue
            f = max(files, key=lambda x: x.stat().st_mtime)
            st = f.stat()
            if _seen.get(str(f)) == (st.st_size, st.st_mtime):
                continue
            if str(f) not in _seen and now.timestamp() - st.st_mtime > FRESH_MIN * 60:
                _seen[str(f)] = (st.st_size, st.st_mtime)
                continue
            try:
                did += turn_over(p.key, role, f, now=now)
            except Exception as e:  # noqa: BLE001 - one unreadable chat must not hide the others
                did.append(f"{p.name}: looking at its last turn failed: {type(e).__name__}: {e}")
            _seen[str(f)] = (st.st_size, st.st_mtime)
    return did


def _slack(n: dict, now: _dt.datetime) -> bool:
    from agentrykit import util
    box = home_dir() / "slack-outbox"
    if not box.is_dir():
        return False
    stamp = f"need-{n['n']}-{int(now.timestamp())}"
    text = (f"{n['project']} needs {n['who']}: {n['what']}\nUntil: {n['until']}\n"
            f"It is still open. Closed with: ak home needs close {n['n']}")
    util.atomic_write(box / f"{stamp}.json", json.dumps({"id": stamp, "kind": "owner_note", "text": text[:3000]},
                                                        ensure_ascii=False) + "\n", mode=0o600)
    return True


def tick(now: _dt.datetime | None = None) -> list[str]:
    """One pass: the ends of turns, messages without an answer, needs that run out, the reminder."""
    from agentrykit import projects as PJ
    now = now or _now()
    did = scan(now)
    with _Store() as s:
        for a in s.a["asks"]:
            if a.get("answered_at") or a.get("told") or _age(a["at"], now) < ANSWER_MIN:
                continue
            a["told"] = _iso(now)
            queued = any(m.get("text", "").startswith(f"#{a['n']} ") for m in PJ.outbox(a["key"]).get(a["role"], []))
            state = ("it was not typed yet: the chat is stopped or its input line is not free" if queued else
                     "the chat has it and its turn is not over")
            tell_home("ak", f"No answer yet to #{a['n']} ({a['project']}, sent {_time(a['at']).astimezone():%H:%M}): "
                            f"{state}. You wrote: {a['text'][:120]}", now)
            did.append(f"{a['project']}: no answer to #{a['n']} after {ANSWER_MIN} min; told the main chat")
        rows = [n for n in s.n["needs"] if n["state"] == "open"]
        for n in rows:
            due = _time(n.get("due")) if n.get("due") else None
            if due and not n.get("slacked") and now >= due - _dt.timedelta(minutes=SLACK_MIN):
                n["slacked"] = _iso(now)
                ok = _slack(n, now)
                if not ok:
                    tell_home("ak", f"Runs out soon, and there is no Slack to tell the owner on: {line(n)}", now)
                did.append(f"{n['project']}: need {n['n']} runs out soon; told the {'owner on Slack' if ok else 'main chat'}")
        if any(_age(n.get("reminded") or n["at"], now) >= REMIND_MIN for n in rows):
            for n in rows:
                n["reminded"] = _iso(now)
            tell_home("ak", f"Still open ({len(rows)}): {'; '.join(line(n) for n in rows)}. "
                            f"Closed with: ak home needs close <number>", now)
            did.append(f"reminded the main chat of {len(rows)} open need(s)")
    return did


# ---------------------------------------------------------------- CLI: ak home needs
def _cmd(a) -> int:
    from agentrykit import owner
    from agentrykit import projects as PJ
    if a.verb == "close":
        key, _ = origin()
        role = owner.chat_role()
        if role and role != "main" and not key and PJ.signer() != PJ.main_name():
            print("ak home needs: a need is closed by Home, the owner or its project's top chat", file=sys.stderr)
            return 2
        if a.number is None:
            print("ak home needs close <number>", file=sys.stderr)
            return 2
        try:
            print(f"closed: {line(close(a.number, PJ.signer(), key))}")
        except ValueError as e:
            print(f"ak home needs: {e}", file=sys.stderr)
            return 2
        return 0
    rows, waiting = open_needs(), unanswered()
    for n in rows:
        print(line(n) + (" (guessed from its words)" if n.get("guess") else ""))
    if not rows:
        print("nothing is needed")
    for w in waiting:
        print(f"no answer yet to #{w['n']} ({w['project']}, {_time(w['at']).astimezone():%d %b %H:%M}): {w['text'][:80]}")
    return 0


def register_home(hs) -> None:
    q = hs.add_parser("needs", help="what the projects need from you or Home, and Home's messages without an answer")
    q.add_argument("verb", nargs="?", choices=("list", "close"), default="list")
    q.add_argument("number", nargs="?", type=int)
    q.set_defaults(func=_cmd)


if __name__ == "__main__":
    try:
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
        from agentrykit import asks
        asks.stop_main(sys.stdin.read())
    except Exception as e:  # noqa: BLE001 - the hook never fails the chat; the ticker looks again
        print(f"asks: {type(e).__name__}: {e}", file=sys.stderr)
    sys.exit(0)
