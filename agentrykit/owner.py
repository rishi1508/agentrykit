"""Who is running this command: the owner at their own terminal, or a chat.

the owner's verbs (`ak trust`, `ak merge --accept-main`,
`--sync-remote`, `ak projects trust`, plugins, turning 47 mode off) no longer refuse a chat: `refusal` says no only
in strict mode (a uid that is not the owner's) and for turning 47 mode on. The caller logs who ran it (`who`),
what and the chat's reason. `owner_only` keeps the old check where something is signed or switched as the owner:
`ak answer`/`ak review` and the web page's keys (decisions signed as the owner), the owner's copy of approvals.*,
the signed review of a protected diff (merge.owner_problem), `ak strict on|off|remove`. A chat is found two ways:

- its own environment carries a kit or Claude Code variable (AGENTRYKIT_ROLE, CLAUDECODE, ...);
- any process above it carries one. `env -u AGENTRYKIT_ROLE ak answer …` scrubs only the child: the shell
  the chat runs commands in still has them, and /proc/<pid>/environ shows it.

The owner's own terminal also has a terminal on stdin and stdout; a chat's tool call has pipes.

In strict mode (agentrykit/strict.py: chats run as `ak-agent`) none of that is read: the kernel's uid decides.
A process that is not the owner's uid is a chat, however it was started; the owner's uid is the owner (their
own AI session included, which still needs a terminal for `refusal`).

Limit, said plainly, for the other tiers: chats run as the owner's Unix user. A process that leaves the chat's tree (a double fork
under a fresh pty with a scrubbed environment) is not seen here; the guard refuses the scrubbing and the
detaching as a second layer. Only a separate Unix user for chats would close it fully (docs/SAFETY.md).
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

from agentrykit import procfs

AGENT_ENV = ("AGENTRYKIT_NAME", "AGENTRYKIT_ROLE", "AGENTRYKIT_TICKET", "CLAUDECODE", "AI_AGENT")
_MAX_DEPTH = 64


def _environ(pid: int) -> dict[str, str] | None:
    try:
        raw = procfs.read(pid, "environ")
    except OSError:
        return None
    out = {}
    for item in raw.split(b"\0"):
        k, sep, v = item.partition(b"=")
        if sep:
            out[k.decode(errors="replace")] = v.decode(errors="replace")
    return out


def _ppid(pid: int) -> int:
    try:
        stat = procfs.text(pid, "stat")
    except OSError:
        return 0
    try:
        return int(stat[stat.rindex(")") + 2:].split()[1])     # comm may hold spaces and ")"
    except (ValueError, IndexError):
        return 0


def _role_in(env: dict) -> str | None:
    if env.get("AGENTRYKIT_ROLE"):
        return env["AGENTRYKIT_ROLE"]
    if any(env.get(k) for k in AGENT_ENV):
        return "chat"
    return None


def ancestor_role() -> str | None:
    """The kit role (or "chat" for any Claude Code session) of the nearest process above this one that runs
    in a chat's environment; None when no ancestor does, or there is no /proc to read."""
    pid, seen = _ppid(os.getpid()), set()
    while pid > 1 and pid not in seen and len(seen) < _MAX_DEPTH:
        seen.add(pid)
        env = _environ(pid)
        if env:
            role = _role_in(env)
            if role:
                return role
        pid = _ppid(pid)
    return None


def kit_role_above() -> str | None:
    """The kit role of the nearest process above that has one, past any that names none. Only for saying who a
    message is from: what a chat may do goes by ancestor_role, whose nearest chat counts."""
    pid, seen = _ppid(os.getpid()), set()
    while pid > 1 and pid not in seen and len(seen) < _MAX_DEPTH:
        seen.add(pid)
        role = (_environ(pid) or {}).get("AGENTRYKIT_ROLE")
        if role:
            return role
        pid = _ppid(pid)
    return None


_ROLE_NAME = re.compile(r"[a-z][a-z0-9-]{0,40}")


def _state_dir(env: dict) -> Path | None:
    if env.get("AGENTRYKIT_STATE_DIR"):
        return Path(env["AGENTRYKIT_STATE_DIR"])
    try:
        from . import board as B
        from . import util
        root = Path(env["AGENTRYKIT_ROOT"]) if env.get("AGENTRYKIT_ROOT") else B.project_root()
        return util.state_dir(root, create=False)
    except Exception:  # noqa: BLE001 - not in a project: nothing recorded to match
        return None


def registry_role(env: dict) -> str | None:
    """The kit role of a chat whose AGENTRYKIT_ROLE is missing (started outside `ak launch`, or the
    variable lost): its session id as recorded in <state>/chats/<role> (agentrykit/share.py), the agent file
    launch gives it (CLAUDE_CODE_AGENT=agentrykit-<role>), or its name ("<project> <Role>", AGENTRYKIT_NAME).
    Asked only when no process above carries a kit role, so a worker cannot shed its own."""
    sid = env.get("CLAUDE_CODE_SESSION_ID", "").strip()
    state = _state_dir(env) if sid else None
    if state and (state / "chats").is_dir():
        for f in sorted((state / "chats").iterdir()):
            try:
                if _ROLE_NAME.fullmatch(f.name) and f.read_text().strip() == sid:
                    return f.name
            except OSError:
                continue
    agent = env.get("CLAUDE_CODE_AGENT", "")
    if agent.startswith("agentrykit-") and _ROLE_NAME.fullmatch(agent[len("agentrykit-"):]):
        return agent[len("agentrykit-"):]
    words = env.get("AGENTRYKIT_NAME", "").split()
    if len(words) >= 2 and _ROLE_NAME.fullmatch(words[-1].lower()) and words[-1].lower() in ("assistant", "lead"):
        return words[-1].lower()
    return None


def chat_role(env=None) -> str | None:
    """The chat this command runs in: its kit role, "chat" for a session with no kit role, None for a person.
    A kit role on any process above beats a bare "chat" here (`env -u AGENTRYKIT_ROLE` changes nothing); with
    none anywhere, the chats registry names it (registry_role). In strict mode the uid alone decides whether
    this is a chat; the variables only name which one."""
    from . import strict
    mine = strict.is_owner()
    if mine is True:
        return None
    env = os.environ if env is None else env
    role = _role_in(env)
    if role in (None, "chat"):
        above = ancestor_role()
        if above and above != "chat" or role is None:
            role = above
    if role == "chat" or (role is None and mine is False):
        role = registry_role(env) or "chat"
    return role


def in_chat() -> bool:
    return chat_role() is not None


def _tty(stream) -> bool:
    try:
        return bool(stream.isatty())
    except (AttributeError, ValueError):
        return False


TOP_ROLES = ("assistant", "lead")
ONLY_TOP_47 = "in 47 mode only the assistant or lead chat may run it"
MODE47_ON = "turning 47 mode on"
MODE47_ON_47 = "turning 47 mode on is the owner's alone, even in 47 mode"


def in_47(root=None) -> bool:
    """47 mode is on for this project (guard.mode47_on): the owner's switch or an `ak --47` run token."""
    from . import guard
    try:
        if root is None:
            from . import board as B
            root = B.project_root()
        return guard.mode47_on(Path(root))
    except Exception:  # noqa: BLE001 - not in a project, or no readable state: not in 47 mode
        return False


def note_47(root=None) -> str:
    """" (in 47 mode only the assistant or lead chat may run it)" for a chat's refusal while 47 mode is on."""
    return f" ({ONLY_TOP_47})" if in_47(root) else ""


def top_chat_role() -> str | None:
    """The top chat's role (assistant or lead) when this command runs in it: its own environment AND the nearest
    chat above agree. A worker that sets AGENTRYKIT_ROLE=lead on one command still has its own role above it."""
    roles = {r for r in (_role_in(os.environ), ancestor_role()) if r}
    if len(roles) == 1 and (r := roles.pop()) in TOP_ROLES:
        return r
    return None


def home_main() -> bool:
    """This command runs in Home's main chat: its own environment says AGENTRYKIT_ROLE=main (set by
    `ak launch main`, agentrykit/launch.py build_home_command) AND the nearest chat above says the same, and no
    project is named (no AGENTRYKIT_ROOT or AGENTRYKIT_TICKET; Home's launch drops AGENTRYKIT_ROOT). A project
    chat (assistant, lead, worker) has its own role on the processes above it, so setting AGENTRYKIT_ROLE=main
    on one command, or scrubbing its variables, does not pass, the same as `top_chat_role`.

    Limit: every chat runs as the owner's Unix user, so this guards against mistakes and a chat approving its own
    commands, like the other chat checks here; it is not a hard security boundary. A process that leaves its
    chat's tree with a forged environment is not seen (the guard refuses that as a second layer)."""
    if os.environ.get("AGENTRYKIT_ROOT") or os.environ.get("AGENTRYKIT_TICKET"):
        return False
    return _role_in(os.environ) == "main" and ancestor_role() == "main"


def refusal(what: str, allow_in_47: bool = True, root=None) -> str | None:
    """Why `what` may not run here: None for everyone, any chat included (the caller logs who, what and
    why). Still refused: a uid that is not the owner's in strict mode, and (allow_in_47=False) turning 47 mode
    on, which stays the owner's alone (`owner_only`)."""
    from . import strict
    if not allow_in_47 or strict.is_owner() is False:
        return owner_only(what, allow_in_47=allow_in_47, root=root)
    return None


def who() -> str:
    """Who runs this, for the logs: "owner (terminal)", or the chat's name and role ("acme Lead (lead chat)")."""
    role = chat_role()
    if not role:
        return "owner (terminal)"
    name = os.environ.get("AGENTRYKIT_NAME", "").strip()
    kind = "a chat" if role == "chat" else f"{role} chat"
    return f"{name} ({kind})" if name else kind


NO_REASON = "(no reason given)"


def owner_only(what: str, allow_in_47: bool = True, root=None) -> str | None:
    """The stricter check, kept for turning 47 mode on and `ak strict on|off|remove`: why `what` may not run here, or None at the owner's own terminal (no chat above, a terminal on stdin
    and stdout). In strict mode: the owner's uid, and a terminal.

    47 mode (the highest privilege: no permission blockers at all): None also for the
    project's top chat (assistant or lead, never a worker or reviewer) while 47 mode is on for `root`, for every
    owner verb. The one exception passes allow_in_47=False: turning 47 mode on (`ak --47`, launch.mode47=true);
    turning it off is allowed. Strict mode still wins: a uid that is not the owner's is refused."""
    from . import strict
    is47 = in_47(root)
    note = f" ({ONLY_TOP_47 if allow_in_47 else MODE47_ON_47})" if is47 else ""
    if strict.is_owner() is False:
        return (f"{what} is for the owner, in their own terminal; this runs as uid {os.getuid()}, not the "
                f"owner's (strict mode: chats run as their own user){note}. "
                "A chat asks through its ticket (`ak board set T-n --status blocked --note \"…\"`)")
    role = chat_role()
    if role:
        if allow_in_47 and is47 and top_chat_role():
            return None
        who = "a chat" if role == "chat" else f"the {role} chat"
        return (f"{what} is for the owner, in their own terminal; this runs inside {who}{note}. "
                "A chat asks through its ticket (`ak board set T-n --status blocked --note \"…\"`)")
    if not (_tty(sys.stdin) and _tty(sys.stdout)):
        return f"{what} is for the owner, in their own terminal (stdin or stdout is not a terminal)"
    return None


def mode47_on_refusal(root=None) -> str | None:
    """Turning 47 mode on: the owner's alone, even for the top chat in 47 mode. Turning it off is not."""
    return refusal(MODE47_ON, allow_in_47=False, root=root)
