"""What needs the human, as one line: `2 need you: ACME-3 asks "Stripe or Razorpay?" · ACME-4 to review`.

The same rule everywhere (cockpit pane, `ak status`, Home, the web queue): a blocked ticket, or a
review ticket that asks the owner, with no decision on it yet.
"""
from __future__ import annotations

from agentrykit import term

_SKIP = ("attached ", "asks the owner", "CHECKPOINT:")


def waiting(t: dict) -> bool:
    if t.get("decision"):
        from agentrykit import web
        if web.decision_ok(t):        # only the owner's signed answer counts; a forged one still waits
            return False
    return t.get("status") == "blocked" or (t.get("status") == "review" and bool(t.get("needs_owner")))


def question(t: dict) -> str:
    """What is asked: the `ask` field, else the latest note that is not a status change."""
    if t.get("ask"):
        return term.clean(t["ask"])
    for n in reversed(t.get("notes") or []):
        text = str(n.get("text") or "").strip()
        if text and not (text.startswith("status ") and " -> " in text) and not text.startswith(_SKIP):
            return term.clean(text)
    return ""


def items(ts: list[dict]) -> list[dict]:
    """Waiting tickets, most urgent first: priority, then blocked before review, then the oldest."""
    pri = {"P0": 0, "P1": 1, "P2": 2}
    return sorted((t for t in ts if waiting(t)),
                  key=lambda t: (pri.get(t.get("priority") or "P1", 1), 0 if t["status"] == "blocked" else 1,
                                 t.get("created", ""), int(t["id"][2:])))


def phrase(t: dict, project: str = "", ask: int = 60) -> str:
    """`project`: that project's ticket key (ACME-3); default this project's."""
    from agentrykit import board as B
    who = B.shown(t["id"], project or None)
    if t["status"] == "review":
        return f"{who} to review"
    q = question(t)
    return f'{who} asks "{term.clip(q, ask)}"' if q else f"{who} is blocked"


def line(ts: list[dict], width: int | None = None, project: str = "") -> str:
    """One line for one project's tickets; "" when nothing waits."""
    return compose([(project, t) for t in items(ts)], width)


def compose(pairs: list[tuple[str, dict]], width: int | None = None) -> str:
    if not pairs:
        return ""
    head = f"{len(pairs)} need{'s' if len(pairs) == 1 else ''} you: "
    text = head + " · ".join(phrase(t, p) for p, t in pairs)
    return term.clip(text, width) if width else text


def machine(width: int | None = None) -> str:
    """The same line across every registered project (Home)."""
    from agentrykit import board as B
    from agentrykit import registry as R
    pairs = []
    try:
        projects = [p for p in R.load() if not p.missing]
    except R.RegistryError:
        return ""
    for p in projects:
        try:
            ts = B.board_for(p.root).all()
        except OSError:
            continue
        key = B.key_of(p.root)              # the key names the project: ACME-3
        pairs += [(key, t) for t in items(ts)]
    return compose(pairs, width)


def loud(text: str, stream) -> str:
    return term.paint(text, term.LOUD, term.colour_on(stream))
