#!/usr/bin/env python3
"""Regenerate docs/captures/*.txt from a throwaway board, so they show what the code prints today.

    python3 tools/captures.py            # write the files
    python3 tools/captures.py --print    # show them instead

The board is made on the spot: eight tickets with long, Hindi, Japanese and escape-laden titles, one of each
state a person meets (running, queued, blocked and asking, in review, parked). Nothing here touches a real
board or state folder. `ak doctor`, `ak settings` and `ak review` are not captured: they print this machine's
own login, paths and diffs, so a capture would be a picture of one computer, not of the screen.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

TITLES = [
    ("Exploratory test of the new checkout on mobile, tablet and the desktop site, with every payment method", ""),
    ("Add a /health endpoint that reports version and uptime", "run"),
    ("Payments: pick a provider for India", "ask"),
    ("Dark mode for the settings and profile screens", "review"),
    ("हिन्दी में भुगतान की रसीद: सभी स्क्रीन पर ताज़ा पाठ और सही तारीख़ दिखाएँ", ""),
    ("日本語のタイトルがターミナルの幅で正しく切れること", ""),
    ("Weekly digest email \x1b[31mred\x1b[0m", "parked"),
    ("Retry failed uploads", "run"),
]
SIZES = {"80x24": (80, 24), "48x24": (48, 24)}


def build(state: Path):
    from agentrykit import board as B
    b = B.Board(state)
    for i, (title, kind) in enumerate(TITLES, 1):
        b.add("developer", title)
        tid = f"T-{i}"
        if kind == "run":
            b.claim(tid, f"shop Developer · {tid}")
        elif kind == "ask":
            b.update(tid, status="blocked", note="Stripe or Razorpay for India? default: Razorpay", ask_owner=True)
        elif kind == "review":
            b.update(tid, status="review", ask_owner=True, note="ready on branch ak/" + tid)
        elif kind == "parked":
            b.update(tid, status="parked", note="wait for the 1.2 release")
    return b


def render() -> dict[str, str]:
    from agentrykit import board as B
    from agentrykit import boardpane as P
    from agentrykit import up
    out: dict[str, str] = {}
    with tempfile.TemporaryDirectory() as d:
        env = {"AGENTRYKIT_STATE_DIR": str(Path(d) / "state")}
        with _env(env):
            b = build(Path(d) / "state")
            ts = b.all()
            now = dt.datetime.now().astimezone() + dt.timedelta(minutes=5)
            for name, (w, h) in SIZES.items():
                out[f"board-pane-{name}.txt"] = "\n".join(
                    P.frame(ts, width=w, height=h, now=now, clock="09:00", sel=2)) + "\n"
            blocked = next(t for t in ts if t["status"] == "blocked")
            out["board-pane-80x24-details.txt"] = "\n".join(P.detail(blocked, width=80, height=24)) + "\n"
            out["board-pane-80x24-help.txt"] = "\n".join(P.help_lines(80, 24)) + "\n"
            out["list-80.txt"] = B.render_list(ts, width=80) + "\n"
            out["list-piped.txt"] = B.render_list(ts) + "\n"
            out["summary.txt"] = up.summary(12) + "\n"
    return {k: _scrub(v) for k, v in out.items()}


def _scrub(text: str) -> str:
    """Keep the captures the same from run to run: the user's own name never goes in one."""
    from agentrykit import board as B
    return text.replace(B.human(), "you")


@contextlib.contextmanager
def _env(values: dict):
    old = {k: os.environ.get(k) for k in values}
    os.environ.update(values)
    try:
        yield
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv not in ([], ["--print"]):
        print(__doc__)
        return 2
    files = render()
    if argv == ["--print"]:
        for name, text in files.items():
            print(f"== {name}\n{text}")
        return 0
    dest = ROOT / "docs" / "captures"
    dest.mkdir(exist_ok=True)
    for name, text in files.items():
        (dest / name).write_text(text)
    print(f"wrote {len(files)} captures to {dest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
