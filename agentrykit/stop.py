"""Stop the team, and start it again:

    ak stop            # this project: no new chats, cockpit closed, watcher and workers stopped
    ak stop --all      # every project on this machine, and Home
    ak resume [--all]  # allow chats again (then `ak up`, or Home starts them)

Stopped is visible: `ak status`, the board pane and `ak projects list` say PAUSED until `ak resume`.
Tickets keep their state; a worker that was mid-ticket is picked up again after `ak resume`.
"""
from __future__ import annotations

import os
import signal
import sys
from pathlib import Path

from agentrykit import board as B
from agentrykit import registry as R


def is_paused(root: Path | None) -> bool:
    """Is this project paused in the machine registry? False for an unregistered project."""
    if root is None:
        return False
    try:
        want = R._main_root(root)
        return any(p.paused for p in R.load() if p.root == want)
    except (R.RegistryError, OSError):
        return False


def stop_project(root: Path) -> list[str]:
    """Pause one project and stop everything it runs. Returns what was done."""
    from agentrykit import headless as H
    from agentrykit import launch as L
    from agentrykit import watcher
    did = []
    p, _ = R.ensure(root)
    R.set_paused(p.key, True, stopped=True)
    cfg = B.kit_config(root)
    state = B.kit_state_dir(root)
    try:
        if L.has_session(cfg):
            L.kill_session(L.session_name(cfg))
            did.append("cockpit closed")
    except L.LaunchError as e:
        did.append(f"cockpit not closed: {e}")
    H.marker(state).unlink(missing_ok=True)
    for w in H.running(state):
        try:
            os.kill(int(w["pid"]), signal.SIGTERM)       # the pid this worker recorded, never a pattern
            did.append(f"stopped {w['ticket']}")
        except (OSError, ValueError) as e:
            did.append(f"{w['ticket']} not stopped: {e}")
    try:
        msg = watcher.stop(root)
        if "not running" not in msg:
            did.append(msg)
    except Exception as e:  # noqa: BLE001 - say what broke and carry on with the rest
        did.append(f"watcher not stopped: {e}")
    return did or ["nothing was running"]


def _here() -> Path | None:
    try:
        root = B.project_root()
    except B.BoardError:
        return None
    from agentrykit import util
    return root if util.config_path(root).is_file() else None


def _targets(all_: bool, verb: str) -> list[Path] | None:
    if all_:
        return [p.root for p in R.load() if not p.missing]
    root = _here()
    if root is None:
        print(f"ak {verb}: not in an AgentryKit project (`ak {verb} --all` for every project)", file=sys.stderr)
    return None if root is None else [root]


def _cmd_stop(a) -> int:
    try:
        roots = _targets(a.all, "stop")
        if roots is None:
            return 2
        for root in roots:
            print(f"{B.kit_config(root).get('project', {}).get('name') or root.name}: PAUSED · "
                  + " · ".join(stop_project(root)))
        if a.all:
            from agentrykit import home
            for line in home.down():
                print(line)
    except R.RegistryError as e:
        print(f"ak stop: {e}", file=sys.stderr)
        return 2
    print(f"Nothing new starts until `ak resume{' --all' if a.all else ''}`.")
    return 0


def _cmd_resume(a) -> int:
    try:
        roots = _targets(a.all, "resume")
        if roots is None:
            return 2
        for root in roots:
            p, _ = R.ensure(root)
            R.set_paused(p.key, False)
            print(f"{p.name}: resumed")
    except R.RegistryError as e:
        print(f"ak resume: {e}", file=sys.stderr)
        return 2
    print("`ak up` opens the cockpit and starts queued work" + (" (or `ak` for Home)." if a.all else "."))
    return 0


def register(sub) -> None:
    s = sub.add_parser("stop", help="stop the team and start nothing new (--all: every project and Home)")
    s.add_argument("--all", action="store_true", help="every registered project on this machine, and Home")
    s.set_defaults(func=_cmd_stop)
    r = sub.add_parser("resume", help="undo `ak stop`: chats may start again")
    r.add_argument("--all", action="store_true", help="every registered project")
    r.set_defaults(func=_cmd_resume)
