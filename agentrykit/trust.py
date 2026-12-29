"""Trust for commands that come from a repo's committed config.

`commands.worktree_setup`, `commands.gate`, `commands.pre_merge`, `lead.command` and `capacity.usage_command` are shell commands
in `.agentrykit/config.toml`, a file anyone with commit access can change. They run only after this
machine's user approved them: once per repo, and again when one of them changes. The approval is a hash of
each command in the owner's own state, `_owner/trust/<project-id>.json` (outside the repo, so a commit cannot
approve itself; owner-only, so a chat running as another user cannot either). Approvals written before that
move, in the project's state dir (`trust.json`), are still read until the owner approves again, which writes
the new file only.

    ak trust            show what waits and ask
    ak trust --yes      approve without asking (you have read them)
    ak trust --show     only show; exit 1 when something waits

Code that runs one of the commands asks `allowed(root, cfg, key)` first and prints `refusal(key)` when it
says no. `ak init` and `ak config set` typed at a terminal approve what the user just wrote.
AGENTRYKIT_TRUST=all trusts every repo's config (CI machines that only ever run their own repos).

Any chat may approve: `ak trust --yes --reason "<why>"`. A chat's
approval is logged with who, the commands, their hashes and the reason ("(no reason given)" when it gave none):
the `trust_approved` event, "Accepted for you" in the task pane, one channel line and logs/direct-actions.jsonl.
Only strict mode (agentrykit/strict.py) still refuses a uid that is not the owner's.

Home's main chat approves for a project with `ak projects trust <project> --yes --reason "<why>"`
(agentrykit/projects.py): `approve_items` records only the commands it printed, logged the same way.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any, Callable

from . import util

KEYS = ("commands.worktree_setup", "commands.gate", "commands.gate_slim", "commands.gate_ready", "commands.gate_rerun", "commands.gate_bisect", "commands.main_check", "commands.main_check_poll", "commands.pre_merge", "lead.command", "capacity.usage_command")
ENV = "AGENTRYKIT_TRUST"
FILE = "trust.json"


def _get(cfg: Any, key: str) -> str:
    cur = getattr(cfg, "data", cfg)
    for part in key.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return ""
        cur = cur[part]
    return str(cur or "").strip()


def commands(cfg: Any) -> dict[str, str]:
    """The non-empty commands this config would run, by key."""
    return {k: v for k in KEYS if (v := _get(cfg, k))}


def _hash(cmd: str) -> str:
    return hashlib.sha256(cmd.encode()).hexdigest()


def _old_file(root: str | os.PathLike) -> Path:
    return util.state_dir(root, create=False) / FILE


def _file(root: str | os.PathLike) -> Path:
    from . import ownerstate
    return ownerstate.owner_dir() / "trust" / f"{ownerstate._pid(root)}.json"


def _approved(root: str | os.PathLike) -> dict[str, str]:
    """The owner's approvals: the new file when it exists (even empty or broken: an old file never speaks
    over it), else the old one."""
    new = _file(root)
    f = new if new.exists() else _old_file(root)
    try:
        data = json.loads(f.read_text())
    except (OSError, ValueError):
        return {}
    got = data.get("commands") if isinstance(data, dict) else None
    return got if isinstance(got, dict) else {}


def trust_all() -> bool:
    return os.environ.get(ENV, "").strip().lower() == "all"


def untrusted(root: str | os.PathLike, cfg: Any) -> dict[str, str]:
    """Commands in this config that the user has not approved (new, or changed since)."""
    if trust_all():
        return {}
    ok = _approved(root)
    return {k: v for k, v in commands(cfg).items() if ok.get(k) != _hash(v)}


def allowed(root: str | os.PathLike, cfg: Any, key: str) -> bool:
    """May the command under `key` run? True when it is empty too (nothing to run)."""
    return key not in untrusted(root, cfg)


class TrustError(Exception):
    pass


def refusal(key: str) -> str:
    return (f"{key} comes from this repo's config and is not approved on this machine yet; "
            f"read it and approve with `ak trust` (it then runs until it changes)")


def approve(root: str | os.PathLike, cfg: Any, reason: str = "") -> Path:
    """Record every command of this config as approved. From a chat (any) each use is logged with who, the
    commands, their hashes and `reason` (`_seen`, logs/direct-actions.jsonl). Strict mode: the owner's uid only."""
    from . import owner
    why = owner.refusal("ak trust", root=root)
    if why:
        raise TrustError(why)
    from . import ownerstate
    waiting = untrusted(root, cfg)
    f = _file(root)
    ownerstate._write(f, json.dumps({"commands": {k: _hash(v) for k, v in commands(cfg).items()}}, indent=1) + "\n")
    if owner.chat_role() and waiting:
        by, reason = owner.who(), " ".join((reason or "").split()) or owner.NO_REASON
        _seen(Path(root), cfg, by, waiting, reason=reason)
        from . import _ccommon as K
        from .projects import _audit
        _audit(Path(root), {"at": K.iso(), "by": by, "verb": "trust", "args": [reason], "ticket": "",
                            "before": None, "after": {k: {"command": v, "sha256": _hash(v)} for k, v in waiting.items()}})
    return f


def approve_items(root: str | os.PathLike, items: dict[str, str]) -> Path:
    """Record exactly `items` ({key: command}) as approved, keeping the approvals already there. The caller
    decides who may (agentrykit/projects.py `trust_actor`); a command changed since `items` was read stays
    unapproved, because its hash differs."""
    from . import ownerstate
    got = {**_approved(root), **{k: _hash(v) for k, v in items.items()}}
    f = _file(root)
    ownerstate._write(f, json.dumps({"commands": got}, indent=1) + "\n")
    return f


def _seen(root: Path, cfg: Any, by: str, waiting: dict, reason: str = "", post: bool = True) -> None:
    """An approval not typed by the owner at `ak trust` (a chat, or Home's main chat): the event log (with each command's
    hash and the reason), the task pane's "Accepted for you" list and, when `post`, one channel line."""
    from . import ownerstate
    from ._ccommon import log_event
    from .board import now
    extra = {"reason": reason, "hashes": {k: _hash(v) for k, v in waiting.items()}} if reason else {}
    log_event(root, "trust_approved", by=by, commands=waiting, **extra)
    ownerstate.add_accepted(root, {"kind": "trust_approved", "at": now(), "by": by, "commands": sorted(waiting),
                                   **({"reason": reason} if reason else {})})
    if not post:
        return
    try:
        from . import channel as CH
        from . import roles as R
        data = getattr(cfg, "data", cfg)
        if CH.enabled(data):
            CH.post(root, f"**commands approved by {by}**: " + "; ".join(f"{k} = {v}" for k, v in waiting.items()),
                    sender="ak trust", to=[R.top_role(data)])
    except Exception:  # noqa: BLE001 - the event and the pane still show it
        pass


def describe(root: str | os.PathLike, cfg: Any) -> list[str]:
    seen = bool(_approved(root))
    wait = untrusted(root, cfg)
    if not wait:
        return []
    head = ("This repo's config changed these commands since you approved them:" if seen
            else "This repo's shared setup (AGENTRYKIT.md, or a committed .agentrykit/) runs these commands on your "
                 "machine:")
    return [head] + [f"  {k:<26} {v}" for k, v in wait.items()]


def ensure(root: str | os.PathLike, cfg: Any, *, interactive: bool | None = None,
           inp: Callable[[str], str] = input, out: Callable[[str], Any] = print) -> bool:
    """Ask once (a terminal only). True when every command may run."""
    lines = describe(root, cfg)
    if not lines:
        return True
    from . import owner
    interactive = (sys.stdin.isatty() and sys.stdout.isatty()) if interactive is None else interactive
    interactive = interactive and not owner.in_chat()          # a chat is never asked
    for line in lines:
        out(line)
    if not interactive:
        out("They will not run until you approve them: `ak trust`")
        return False
    try:
        yes = inp("Run them here? [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        yes = False
    if yes:
        approve(root, cfg)
        return True
    out("Not approved: they will not run (`ak trust` asks again)")
    return False


def _cmd(a) -> int:
    from . import config as C
    root = util.find_project_root()
    if not root or not util.config_path(root).is_file():
        print("ak trust: no .agentrykit/config.toml here or above", file=sys.stderr)
        return 2
    root = util.git_common_root(root) or root
    cfg = C.load(root)
    from . import gatescript
    gatescript.record(root, cfg.data)          # an out-of-repo gate script gets its version here too
    from . import owner, strict
    if not a.show and strict.is_owner() is False:      # strict: refused by uid, even with nothing waiting
        print(f"ak trust: {owner.refusal('ak trust')}", file=sys.stderr)
        return 2
    if not untrusted(root, cfg):
        n = len(commands(cfg))
        print(f"nothing waits: {n} command(s) approved" if n else "this config runs no commands")
        return 0
    if a.show:
        for line in describe(root, cfg):
            print(line)
        return 1
    why = owner.refusal("ak trust", root=root)
    if why:
        for line in describe(root, cfg):
            print(line)
        print(f"ak trust: {why}", file=sys.stderr)
        return 2
    if a.yes:
        for line in describe(root, cfg):
            print(line)
        approve(root, cfg, reason=getattr(a, "reason", ""))
        print("approved")
        return 0
    return 0 if ensure(root, cfg) else 1


def register(sub) -> None:
    p = sub.add_parser("trust", help="approve the commands this repo's config runs (gate, worktree setup, ...)")
    p.add_argument("--yes", "-y", action="store_true", help="approve without asking")
    p.add_argument("--show", action="store_true", help="only show what waits; exit 1 when something does")
    p.add_argument("--reason", default="", help="why (logged with who and the commands; any chat may approve)")
    p.set_defaults(func=_cmd)
