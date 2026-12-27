"""Small terminal helpers shared by the board pane, status and the review command: display width,
truncation, short ages, local clock times, and colour that is off for pipes, NO_COLOR and dumb terminals."""
from __future__ import annotations

import datetime as _dt
import functools
import os
import re
import sys
import unicodedata

_ESC = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")


def clean(text) -> str:
    """One printable line: no escape sequences, no control bytes, runs of whitespace collapsed."""
    s = _ESC.sub("", str(text or ""))
    if s.isascii():             # the common case, without a lookup per character (a 4,000-ticket list)
        return " ".join(s.translate(_ASCII_CTRL).split())
    s = "".join(" " if c in "\n\r\t\v\f" else c for c in s if c in "\n\r\t\v\f" or unicodedata.category(c)[0] != "C")
    return " ".join(s.split())


_ASCII_CTRL = {c: (" " if chr(c) in "\n\r\t\v\f" else None) for c in list(range(32)) + [127]}


def safe_text(text, lines: bool = True) -> str:
    """Text an agent wrote, made safe to show the owner (cockpit, `ak board show`, the web page): escape sequences and every C0/C1 control go (an 8-bit CSI too), so nothing an agent writes can
    move the owner's cursor, retitle a window or type into a pane. `lines` keeps line breaks and tabs."""
    s = _ESC.sub("", str(text if text is not None else ""))
    keep = "\n\t" if lines else ""
    return "".join(c for c in s if c in keep or not (c < " " or "\x7f" <= c <= "\x9f"))


@functools.lru_cache(maxsize=4096)
def _cw(c: str) -> int:
    if unicodedata.combining(c) or unicodedata.category(c) in ("Mn", "Me", "Mc", "Cf"):
        return 0                # marks and joiners sit on their letter (Devanagari signs, ZWJ): no column of their own
    return 2 if unicodedata.east_asian_width(c) in ("W", "F") else 1


def width(s: str) -> int:
    """Columns `s` takes on screen (escape sequences take none)."""
    s = _ESC.sub("", s)
    return len(s) if s.isascii() else sum(_cw(c) for c in s)


def clip(s: str, n: int) -> str:
    """`s` cut to at most `n` columns, ending in … when something was cut."""
    if n <= 0:
        return ""
    if s.isascii() and "\x1b" not in s:  # one column per character: no per-character lookup
        return s if len(s) <= n else s[:n - 1].rstrip() + "…"
    if "\x1b" in s and width(s) <= n:
        return s
    used, cut = 0, None
    for i, c in enumerate(s):          # one pass that stops soon after n columns (a long title is not measured whole)
        used += _cw(c)
        if cut is None and used > n - 1:
            cut = i
        if used > n:
            return s[:cut].rstrip() + "…"
    return s


def pad(s: str, n: int) -> str:
    return s + " " * max(0, n - width(s))


def parse(iso: str) -> _dt.datetime | None:
    try:
        t = _dt.datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.astimezone()


def age(iso: str, now: _dt.datetime | None = None) -> str:
    """How long ago, in at most three characters: now, 5m, 3h, 2d, 3w."""
    t = parse(iso)
    if t is None:
        return ""
    secs = ((now or _dt.datetime.now().astimezone()) - t).total_seconds()
    if secs < 60:
        return "now"
    for unit, size in (("m", 60), ("h", 3600), ("d", 86400)):
        n = int(secs // size)
        if n < {"m": 60, "h": 24, "d": 14}[unit]:
            return f"{n}{unit}"
    return f"{min(99, int(secs // (7 * 86400)))}w"


def local_hm(iso: str, now: _dt.datetime | None = None) -> str:
    """A timestamp in any zone as local clock time: 14:05 today, else 11 Nov 14:05."""
    t = parse(iso)
    if t is None:
        return str(iso or "never")
    now = now or _dt.datetime.now().astimezone()
    t = t.astimezone(now.tzinfo)
    return t.strftime("%H:%M") if t.date() == now.date() else f"{t.day} {t.strftime('%b %H:%M')}"


def colour_on(stream, env=None) -> bool:
    env = os.environ if env is None else env
    return bool(getattr(stream, "isatty", lambda: False)()) and not env.get("NO_COLOR") and env.get("TERM") != "dumb"


def paint(s: str, code: str, on: bool = True) -> str:
    return f"\x1b[{code}m{s}\x1b[0m" if on and code and s else s


LOUD = "1;31"      # bold red: readable on dark and light backgrounds
DIM = "2"


# ASCII stand-ins for the symbols the kit draws, for a terminal that cannot show UTF-8 (AGENTRYKIT_ASCII=1 forces it)
_GLYPHS = str.maketrans({"·": "-", "…": "...", "↓": "v", "↑": "^", "→": "->", "←": "<-", "›": ">", "❯": ">",
                         "○": "o", "◯": "o", "●": "*", "◆": "*", "✶": "*", "▲": "^", "✓": "v", "✕": "x", "—": "-",
                         "–": "-", "▏": "|", "│": "|", "─": "-", "━": "-", "╭": "+", "╮": "+", "╰": "+", "╯": "+",
                         "“": '"', "”": '"', "‘": "'", "’": "'", "÷": "/", "§": "S", "☰": "=", "⚠": "!"})


def needs_ascii(encoding: str | None = None) -> bool:
    if os.environ.get("AGENTRYKIT_ASCII", "") not in ("", "0"):
        return True
    enc = encoding or getattr(sys.stdout, "encoding", None)
    if not isinstance(enc, str) or not enc:     # an in-memory or stand-in stream takes any text
        return False
    try:
        "·›…↓●✓─".encode(enc)
        return False
    except (UnicodeEncodeError, LookupError):
        return True


def ascii_glyphs(s: str) -> str:
    return s.translate(_GLYPHS)


class AsciiOut:
    """Wraps a text stream: symbols become their ASCII stand-ins, anything else unshowable becomes '?'."""

    def __init__(self, inner):
        self._inner = inner
        try:
            inner.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass

    def write(self, s: str) -> int:
        return self._inner.write(ascii_glyphs(s))

    def __getattr__(self, name):
        return getattr(self._inner, name)


# ------------------------------------------------------------------ live panes in tmux
CLEAR = "\x1b[H\x1b[2J\x1b[3J"      # a full redraw: home, clear the screen, drop the scrollback
POPUP_ENV = "AGENTRYKIT_POPUP"       # set inside a popup, so a popup never opens another


def scrub(env=None) -> None:
    """A live pane keeps no scrollback: drop tmux's history of this pane after a frame (outside tmux, nothing)."""
    pane = (os.environ if env is None else env).get("TMUX_PANE")
    if pane:
        import subprocess
        subprocess.run(["tmux", "-u", "clear-history", "-t", pane], capture_output=True, check=False)


def mark_view(env=None) -> None:
    """This pane draws a live view (board, task box): the cockpit's wheel never puts it in copy-mode, which would
    freeze its last frame (cockpitbar WheelUpPane). Outside tmux, nothing."""
    pane = (os.environ if env is None else env).get("TMUX_PANE")
    if pane:
        import subprocess
        subprocess.run(["tmux", "-u", "set-option", "-p", "-t", pane, "@ak_view", "1"], capture_output=True,
                       check=False)


def popup(argv: list[str], title: str, cwd=None, env=None) -> bool:
    """Run `argv` in a tmux popup over most of the window (90% x 85%, like the inbox) and wait for it to close.
    False when there is no tmux client to show it on (or this is already a popup): the caller runs it in place."""
    e = os.environ if env is None else env
    if not e.get("TMUX") or not e.get("TMUX_PANE") or e.get(POPUP_ENV):
        return False
    import shlex
    import subprocess
    cmd = ["tmux", "-u", "display-popup", "-E", "-w", "90%", "-h", "85%", "-T", f" {title} ",
           "-e", f"{POPUP_ENV}=1"] + (["-d", str(cwd)] if cwd else []) + ["--", shlex.join(argv)]
    return subprocess.run(cmd, capture_output=True, check=False).returncode == 0
