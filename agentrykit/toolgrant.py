"""Per-ticket tool escalation: a worker that starts lean can ask for a tool outside its list.

    ak tools ask T-3 NotebookEdit --why "the fix is in a notebook" --checkpoint "done A; next B"
    ak tools grant T-3 [NotebookEdit]      # the lead or the human
    ak tools deny T-3 --note "use Bash + jq instead"

A chat's tools are fixed when it starts, so a grant takes effect by a restart: the worker writes a
checkpoint, retires, and the next start of that ticket gets the role's tools plus the ticket's granted
ones (`tools` on the ticket; read by `launch.build_command`). Tools in `launch.auto_grant_tools`
("*" = any) are granted at once; anything else blocks the ticket with the request for the lead.
Under `ak do` (no lead) the person at the terminal answers instead.
"""
from __future__ import annotations

import re
import sys

from agentrykit import board as B

TOOL_RE = re.compile(r"^[A-Z][A-Za-z0-9_]*$")


class ToolError(Exception):
    pass


def parse_tools(items) -> list[str]:
    out: list[str] = []
    for x in items if isinstance(items, (list, tuple)) else [items]:
        for name in re.split(r"[,\s]+", str(x or "")):
            if not name:
                continue
            if not TOOL_RE.match(name):
                raise ToolError(f"{name!r} is not a built-in tool name (e.g. NotebookEdit, WebFetch)")
            if name not in out:
                out.append(name)
    return out


def auto_grant(cfg: dict) -> list[str]:
    v = cfg.get("launch", {}).get("auto_grant_tools") or []
    return [str(x) for x in (v if isinstance(v, (list, tuple)) else re.split(r"[,\s]+", str(v))) if str(x)]


def effective_tools(cfg: dict, role: str, ticket: dict | None) -> str:
    """The role's --tools list plus what the ticket was granted; "" = the full set (no flag)."""
    from agentrykit.launch import role_tools
    base = role_tools(cfg, role)
    if not base:
        return ""
    have = base.split(",")
    return ",".join(have + [x for x in (ticket or {}).get("tools") or [] if x not in have])


def ask(board: B.Board, cfg: dict, tid: str, tools: list[str], why: str, checkpoint: str = "",
        oneshot: bool = False, by: str | None = None) -> tuple[str, str]:
    """Returns (outcome, message): outcome is have | granted | asked."""
    t = board.get(tid)
    if not why.strip():
        raise ToolError("say why (--why): the lead decides from it")
    have = effective_tools(cfg, t["role"], t)
    if not have:
        return "have", "This role already has every tool; use it."
    want = [x for x in tools if x not in have.split(",")]
    if not want:
        return "have", f"You already have {', '.join(tools)}; if it is missing, say so on the ticket."
    if not checkpoint.strip() and not t.get("checkpoint"):
        raise ToolError("write where you are first (--checkpoint \"...\"): the restart resumes from it")
    auto = auto_grant(cfg)
    names = ", ".join(want)
    if "*" in auto or all(x in auto for x in want):
        board.update(tid, tools=(t.get("tools") or []) + want, tool_request={}, checkpoint=checkpoint or None,
                     note=f"TOOLS granted ({names}; launch.auto_grant_tools): {why}", by=by)
        if oneshot:
            return "granted", f"Granted {names}. Commit your work, then run `ak retire`: `ak do` restarts you with it."
        board.requeue(tid, f"restart with {names}", by=by)
        return "granted", (f"Granted {names}. Commit your work, then run `ak retire` now: {tid} restarts with "
                           f"{names} from your checkpoint.")
    req = {"tools": want, "why": why, "at": B.now(), "by": by or B.me()}
    if oneshot:
        board.update(tid, tool_request=req, checkpoint=checkpoint or None,
                     note=f"TOOL REQUEST: {names}: {why}", by=by)
        return "asked", "Asked the person at the terminal. Commit your work, then run `ak retire`."
    board.update(tid, status="blocked", tool_request=req, checkpoint=checkpoint or None,
                 note=f"TOOL REQUEST: {names}: {why}. Grant: `ak tools grant {tid}`; refuse: "
                      f"`ak tools deny {tid} --note \"...\"`", by=by)
    return "asked", (f"Asked the lead for {names}; {tid} is blocked until then. Commit your work, then run "
                     f"`ak retire`: it restarts from your checkpoint with the answer.")


def grant(board: B.Board, tid: str, tools: list[str] | None = None, by: str | None = None) -> str:
    t = board.get(tid)
    req = t.get("tool_request") or {}
    tools = tools or list(req.get("tools") or [])
    if not tools:
        raise ToolError(f"{tid} has no tool request; name the tool: ak tools grant {tid} <Tool>")
    have = list(t.get("tools") or [])
    board.update(tid, tools=have + [x for x in tools if x not in have], tool_request={},
                 note=f"TOOLS granted: {', '.join(tools)}", by=by)
    if t["status"] == "blocked" and req:
        board.requeue(tid, f"restart with {', '.join(tools)}", by=by)
        return f"{tid}: granted {', '.join(tools)}; requeued, the next start has it."
    return f"{tid}: granted {', '.join(tools)}; it applies from the ticket's next start."


def deny(board: B.Board, tid: str, note: str, by: str | None = None) -> str:
    t = board.get(tid)
    if not t.get("tool_request"):
        raise ToolError(f"{tid} has no tool request")
    board.update(tid, tool_request={}, note=f"TOOL REQUEST refused: {note or 'no reason given'}", by=by)
    if t["status"] == "blocked":
        board.requeue(tid, "tool refused; go on without it (see the note)", by=by)
    return f"{tid}: refused; requeued with your note."


def pending(tickets: list[dict]) -> list[str]:
    """Lines for `ak status`: the open tool requests."""
    return [f"  {t['id']} {', '.join(t['tool_request'].get('tools') or [])}: {t['tool_request'].get('why', '')[:70]}"
            for t in tickets if t.get("tool_request")]


def _cmd(a) -> int:
    import os
    board = B.board_for(B.project_root())
    try:
        tid = B.norm_id(a.id)
        if a.action == "ask":
            cfg = B.kit_config(B.project_root())
            _, msg = ask(board, cfg, tid, parse_tools(a.tools), a.why or "", a.checkpoint or "",
                         oneshot=bool(os.environ.get("AGENTRYKIT_ONESHOT")))
        elif a.action == "grant":
            msg = grant(board, tid, parse_tools(a.tools) or None)
        else:
            msg = deny(board, tid, a.note or "")
    except (ToolError, B.BoardError) as e:
        print(f"ak tools: {e}", file=sys.stderr)
        return 2
    print(msg)
    return 0


def register(sub) -> None:
    p = sub.add_parser("tools", help="a worker asks for a tool outside its lean list; the lead grants or refuses")
    p.add_argument("action", choices=["ask", "grant", "deny"])
    p.add_argument("id", help="ticket, e.g. T-3")
    p.add_argument("tools", nargs="*", help="tool names, e.g. NotebookEdit (grant: empty = what was asked)")
    p.add_argument("--why", help="ask: what the tool is for")
    p.add_argument("--checkpoint", help="ask: where the work stands; the restart resumes from it")
    p.add_argument("--note", help="deny: what to do instead")
    p.set_defaults(func=_cmd)
