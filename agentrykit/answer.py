"""The owner's decisions from the terminal:

    ak answer                       # what needs you, with the command for each
    ak answer T-4 "Razorpay"        # answer a blocked ticket: it goes back to work with your answer
    ak review                       # tickets waiting to be checked
    ak review T-7                   # summary + diff (coloured, paged), then: approve, reject, reply or skip
    ak review T-7 --approve | --reject "why" | --reply "…"

These take the same path as the web page's buttons (`web.decide`): one decision on the ticket, signed with
the owner's key (`web.decision_ok`), one audit line, one event for the top chat. Only the owner can use
them: the command itself checks for the owner's own terminal (agentrykit/owner.py: a terminal on stdin and
stdout, no chat in the process tree above it), and the guard denies a chat the commands and the key.
"""
from __future__ import annotations

import sys
from pathlib import Path

from agentrykit import board as B
from agentrykit import needs, owner, term

AGENT_ENV = owner.AGENT_ENV
DONE = {"approve": "approved", "reject": "rejected", "reply": "answered"}


class AnswerError(Exception):
    pass


def is_agent(env=None) -> bool:
    """Is this command running inside a chat (a kit chat, or any Claude Code session), by its own environment
    or any process above it?"""
    return owner.chat_role(env) is not None


def decide(root: Path, tid: str, verdict: str, text: str = "") -> dict:
    """Record the owner's decision through the web page's own path. Refused inside a chat."""
    from agentrykit import registry as R
    from agentrykit import web
    why = owner.owner_only("answering or approving")   # kept: a decision signed as the owner
    if why:
        raise AnswerError(why + "; or use the web page")
    try:
        p, _ = R.ensure(root)
        board = B.board_for(root)
        t = board.get(tid)
        if t["status"] in ("blocked", "review") and not web.waiting(t):
            # Not in the owner's queue (no --ask-owner, or an answer that is not the owner's): the owner
            # picked it up themselves, so it is asked now and answered through the signed path.
            board.update(t["id"], ask_owner=True, by="ak answer" if t["status"] == "blocked" else "ak review")
        # Past the refusal inside a chat only in 47 mode: the top chat's own decision, under its own name
        by = web.by_47() if owner.chat_role() else web.BY_TERMINAL
        return web.decide(p.key, t["id"], verdict, text, by=by)
    except (web.WebError, R.RegistryError, B.BoardError) as e:
        raise AnswerError(str(e)) from None


def _not_this_uid() -> None:
    """Strict mode, run as a chat's own user: refuse by uid before the ticket lookup. That user cannot read the
    owner's board, so the lookup would end at a misleading 'no ticket T-n'."""
    from agentrykit import strict
    if strict.is_owner() is False:
        raise AnswerError(owner.refusal("answering or approving") + "; or use the web page")


def _said(t: dict, verdict: str, text: str) -> str:
    then = {"approve": "the top chat merges it", "reject": "it goes back to its worker",
            "reply": "it goes back to work with your answer" if t["status"] != "review" else "the top chat reads it"}
    return f"{B.shown(t['id'])} {DONE[verdict]}" + (f": {text}" if text else "") + f" ({then[verdict]})"


def _input(prompt: str) -> str:
    try:
        return input(prompt)
    except (EOFError, KeyboardInterrupt):
        print()
        return ""


def waiting_list(root: Path) -> str:
    ts = B.board_for(root).all()
    items = needs.items(ts)
    if not items:
        return "Nothing needs you."
    lines = [needs.line(ts).split(":")[0] + ":"]
    for t in items:
        lines.append(f"  {needs.phrase(t, ask=200)}")
        lines.append(f"      ak review {B.shown(t['id'])}" if t["status"] == "review" else f'      ak answer {B.shown(t["id"])} "<your answer>"')
    return "\n".join(lines)


def answer(root: Path, tid: str, text: str, *, out=None, ask=_input, tty: bool | None = None) -> int:
    out = out or sys.stdout
    tty = sys.stdin.isatty() if tty is None else tty
    try:
        _not_this_uid()
        t = B.board_for(root).get(tid)
        text = (text or "").strip()
        if not text:
            if not needs.waiting(t):
                raise AnswerError(f"{B.shown(t['id'])} is not waiting for an answer (status {t['status']})")
            if not tty:
                raise AnswerError(f'give the answer: ak answer {B.shown(t["id"])} "<your answer>"')
            q = needs.question(t)
            out.write(f"{B.shown(t['id'])} {term.clean(t['title'])}\n" + (f"  asks: {q}\n" if q else ""))
            out.flush()
            text = ask("Your answer (empty = leave it): ").strip()
            if not text:
                out.write("Left as it is.\n")
                return 1
        decide(root, t["id"], "reply", text)
        out.write(_said(t, "reply", text) + "\n")
    except (AnswerError, B.BoardError) as e:
        print(f"ak answer: {e}", file=sys.stderr)
        return 2
    return 0


def review_list(root: Path) -> str:
    ts = [t for t in B.board_for(root).all() if t["status"] == "review"]
    if not ts:
        return "Nothing is waiting to be checked."
    idw = max(len(B.shown(t["id"])) for t in ts)
    return "\n".join([f"{len(ts)} to review:"] + [
        f"  {B.shown(t['id']):<{idw}}  {term.clean(t['title'])[:70]}  ({term.age(t.get('updated', ''))})" for t in ts]
        + [f"Look at one: ak review {B.shown(ts[0]['id'])}"])


def summary(root: Path, t: dict, colour: bool = False) -> str:
    """What the owner reads before deciding: the ticket, its last word, then the diff since main."""
    from agentrykit import diffview
    head = [term.paint(f"{B.shown(t['id'])} {term.clean(t['title'])}", "1", colour)]
    said = needs.question(t)
    if said:
        head.append(f"  {said}")
    main = B.kit_config(root).get("project", {}).get("main_branch") or "main"
    br = diffview.branch_for(root, t)
    try:
        diff = diffview.text(root, main, br, colour) if br else ""
    except RuntimeError as e:
        diff = f"(diff failed: {e})\n"
    if not diff:
        diff = (f"No diff: {br} has nothing that is not already on {main}.\n" if br
                else f"No diff: no branch for {B.shown(t['id'])} in this repository.\n")
    return "\n".join(head) + "\n\n" + diff


def review(root: Path, tid: str, verdict: str = "", text: str = "", *, out=None, ask=_input, tty: bool | None = None,
           pager: bool = True) -> int:
    from agentrykit import diffview
    out = out or sys.stdout
    tty = sys.stdin.isatty() if tty is None else tty
    try:
        if verdict:
            _not_this_uid()
        t = B.board_for(root).get(tid)
        text = (text or "").strip()
        if verdict:
            if verdict in ("reject", "reply") and not text:
                raise AnswerError(f"say why: ak review {B.shown(t['id'])} --{verdict} \"<what to change>\"")
            t2 = decide(root, t["id"], verdict, text)
            out.write(_said(t2, verdict, text) + "\n")
            return 0
        if t["status"] != "review":
            raise AnswerError(f"{B.shown(t['id'])} is not in review (status {t['status']})"
                              + (f'; answer it with: ak answer {B.shown(t["id"])} "<your answer>"' if needs.waiting(t) else ""))
        diffview.show(summary(root, t, term.colour_on(out)), out, pager=pager)
        hint = f'ak review {B.shown(t["id"])} --approve   |   --reject "<what to change>"   |   --reply "<a note>"'
        if not tty or is_agent():
            out.write(f"\nDecide: {hint}\n")
            return 0
        word = ask("\nType approve, reject, reply or skip, then Enter: ").strip().lower()
        if word not in ("approve", "reject", "reply"):
            out.write(f"Left in review. Later: {hint}\n")
            return 0
        if word != "approve":
            text = ask("What should change? " if word == "reject" else "Your note: ").strip()
            if not text:
                out.write("Nothing typed; left in review.\n")
                return 0
        t2 = decide(root, t["id"], word, text)
        out.write(_said(t2, word, text) + "\n")
    except (AnswerError, B.BoardError) as e:
        print(f"ak review: {e}", file=sys.stderr)
        return 2
    return 0


def answer_here(root: Path, tid: str) -> int:
    """From the board pane's `a` key."""
    return answer(root, tid, "")


def review_here(root: Path, tid: str) -> int:
    """From the board pane's `r` key."""
    return review(root, tid)


# ---------------------------------------------------------------- board actions (the board pane's keys + palette)
# Each takes a palette.Context and returns what to tell the owner. Empty input at a prompt cancels; a required
# answer (a block's question, a park's un-park condition) is asked for until given or cancelled.

class Cancelled(Exception):
    pass


def _need(ctx, prompt: str, required: bool = True, default: str = "") -> str:
    shown = f"{prompt} [{default}]: " if default else f"{prompt}: "
    while True:
        v = (ctx.ask(shown) or "").strip() or default
        if v or not required:
            return v
        ctx.say("  (needed; Ctrl-C or an empty line twice cancels)")
        v = (ctx.ask(shown) or "").strip() or default
        if v:
            return v
        raise Cancelled


def _pick(ctx, prompt: str, options: list[str], default: str = "") -> str:
    """A choice by number or by name (a prefix is enough)."""
    ctx.say("  " + "  ".join(f"{i}) {o}" for i, o in enumerate(options, 1)))
    v = _need(ctx, prompt, default=default)
    if v.isdigit() and 1 <= int(v) <= len(options):
        return options[int(v) - 1]
    hit = [o for o in options if o.lower().startswith(v.lower())]
    if len(hit) == 1 or v in options:
        return v if v in options else hit[0]
    raise B.BoardError(f"{v!r} is not one of: {', '.join(options)}")


def _roles(ctx) -> list[str]:
    try:
        roles = list(B.kit_config(ctx.root).get("roles", {})) if ctx.root else []
    except Exception:  # noqa: BLE001 - no readable config: offer the usual role
        roles = []
    return roles or ["developer"]


def act_add(ctx, source: str = "", title: str = "") -> str:
    roles = _roles(ctx)
    role = _pick(ctx, "Role", roles, "developer" if "developer" in roles else roles[0])
    pri = _pick(ctx, "Priority", list(B.PRIORITIES), "P1")
    title = _need(ctx, "Title", default=title)
    scope = _need(ctx, "Scope (optional)", required=False)
    t = ctx.board.add(role, title, scope, priority=pri, source=source, by=B.human())
    return f"{B.shown(t['id'])} added ({role}, {pri}): {t['title']}"


def act_note(ctx) -> str:
    t = ctx.board.update(ctx.ticket["id"], note=_need(ctx, f"Note on {B.shown(ctx.ticket['id'])}"), by=B.human())
    return f"{B.shown(t['id'])}: note added"


def act_block(ctx) -> str:
    q = _need(ctx, f"Why is {B.shown(ctx.ticket['id'])} blocked (the question; required)")
    t = ctx.board.update(ctx.ticket["id"], status="blocked", note=q, by=B.human(), by_owner=B.owner_session())
    return f"{B.shown(t['id'])} [blocked]: {q}"


def act_park(ctx) -> str:
    cond = _need(ctx, f"Un-park {B.shown(ctx.ticket['id'])} when (required)")
    t = ctx.board.update(ctx.ticket["id"], status="parked", note=f"un-park when {cond}", by=B.human(),
                         by_owner=B.owner_session())
    return f"{B.shown(t['id'])} [parked] until {cond}"


def act_status(ctx) -> str:
    cur = ctx.ticket["status"]
    st = _pick(ctx, f"New status for {B.shown(ctx.ticket['id'])} (now {cur})", [s for s in B.STATUSES if s != cur])
    if st == "blocked":
        return act_block(ctx)
    if st == "parked":
        return act_park(ctx)
    note = _need(ctx, "Note (optional)", required=False)
    t = ctx.board.update(ctx.ticket["id"], status=st, note=note or None, by=B.human(), by_owner=B.owner_session())
    return f"{B.shown(t['id'])} [{B.SHOWN_STATUS.get(t['status'], t['status'])}]"


def act_requeue(ctx) -> str:
    note = _need(ctx, f"Requeue {B.shown(ctx.ticket['id'])}: a note for the next chat (optional)", required=False)
    t = ctx.board.requeue(ctx.ticket["id"], note, by=B.human(), by_owner=B.owner_session())
    if ctx.root:
        B.stop_after_requeue(t["id"], f"{B.shown(t['id'])} was requeued by {B.human()}; a fresh chat takes it over")
    return f"{B.shown(t['id'])} back in the queue"


def act_take(ctx) -> str:
    t = ctx.board.take(ctx.ticket["id"], B.human(), by_owner=B.owner_session())
    if ctx.root:
        try:
            B._stop_chat(t["id"], f"{t['owner']} took {B.shown(t['id'])} over")
        except Exception as e:  # noqa: BLE001 - the take stands; say what was not stopped
            ctx.say(f"its chat was not stopped ({e}): close it so two do not work on it")
    return f"{B.shown(t['id'])} taken by {t['owner']}; no agent will be started on it (R gives it back)"


def act_release(ctx) -> str:
    t = ctx.board.get(ctx.ticket["id"])
    if not (t.get("claim") or {}).get("human"):
        raise B.BoardError(f"{B.shown(t['id'])} is not taken by a person; u requeues it")
    note = _need(ctx, "Note (optional)", required=False)
    t = ctx.board.requeue(t["id"], f"released by {B.human()}" + (f": {note}" if note else ""), by=B.human(),
                          by_owner=B.owner_session())
    return f"{B.shown(t['id'])} released, back in the queue"


def act_inbox_add(ctx) -> str:
    from agentrykit import inbox
    item = inbox.Inbox(ctx.board).add(_need(ctx, "Inbox: what to remember"), by=B.human())
    return f"{item['id']} in the inbox (route it to a ticket with I)"


def act_inbox_route(ctx) -> str:
    from agentrykit import inbox
    box = inbox.Inbox(ctx.board)
    items = box.open_items()
    if not items:
        return "The inbox is empty."
    for i in items:
        ctx.say(f"  {i['id']}  {term.clean(i['text'])[:100]}")
    iid = _need(ctx, "Which item", default=items[0]["id"]).upper()
    if iid.isdigit():
        iid = f"I-{iid}"
    item = next((i for i in items if i["id"] == iid), None)
    if not item:
        raise B.BoardError(f"no open inbox item {iid}")
    to = _need(ctx, "To ticket KEY-n, or new", default="new")
    if to.lower() == "new":
        msg = act_add(ctx, source=iid, title=item["text"][:120])
        to = msg.split()[0]
    box.route(iid, to, by=B.human())
    return f"{iid} -> {B.shown(B.norm_id(to, ctx.board.key), ctx.board.key)}"


def run_action(ctx, fn) -> str:
    """Run one action; a cancel or a refusal comes back as the message, never as a traceback."""
    try:
        return fn(ctx)
    except (Cancelled, KeyboardInterrupt, EOFError):
        return "Cancelled; nothing changed."
    except (B.BoardError, ValueError) as e:
        return f"Not done: {e}"


def _cmd_answer(a) -> int:
    root = B.project_root()
    if not a.ticket:
        print(waiting_list(root))
        return 0
    return answer(root, a.ticket, " ".join(a.text))


def _cmd_review(a) -> int:
    root = B.project_root()
    if not a.ticket:
        print(review_list(root))
        return 0
    verdict = "approve" if a.approve else "reject" if a.reject is not None else "reply" if a.reply is not None else ""
    return review(root, a.ticket, verdict, a.reject or a.reply or "", pager=not a.no_pager)


def register(sub) -> None:
    p = sub.add_parser("answer", help='answer a blocked ticket: ak answer T-4 "…" (no ticket: what needs you)')
    p.add_argument("ticket", nargs="?")
    p.add_argument("text", nargs="*", help="your answer; left out on a terminal, you are asked")
    p.set_defaults(func=_cmd_answer)
    r = sub.add_parser("review", help="check a finished ticket: its diff, then approve, reject or reply")
    r.add_argument("ticket", nargs="?")
    g = r.add_mutually_exclusive_group()
    g.add_argument("--approve", action="store_true")
    g.add_argument("--reject", metavar="WHY")
    g.add_argument("--reply", metavar="NOTE")
    r.add_argument("--no-pager", action="store_true", help="print the diff straight to the terminal")
    r.set_defaults(func=_cmd_review)
