"""Strict tier: only the owner's side pushes or deploys.

Agents hold no credentials: their own `git push` fails at the remote. What reaches the remote goes through here,
in the owner's process (akd for a chat, or the owner's own terminal), with the owner's git:

- `push_main`: after a strict land, with `merge.push = true`, main goes to the remote, but only the sha the gate
  left (`ownerstate.recorded_main`) and only when approvals.push is off on both sides (`effective_approvals`).
- `push_branch` (`ak push-branch`): the ticket's quarantine ref (`refs/agentrykit/incoming/<T>`, from a verified
  bundle) goes to `agentrykit/<T>` on the remote. Never the agent's repo. A branch that touches protected paths
  needs the owner when a chat asks: pushing it can start the remote's CI with the repo's secrets.
- PR mode lives in `strict_merge.land`: the gated candidate is pushed the same way and a PR opened.
- `deploy` (`ak deploy deploy|release`): `commands.deploy|release` in a fresh checkout of the recorded main sha,
  only when the owner turned approvals.deploy|release off (or the owner runs it in their own terminal).
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

from agentrykit import clones, ownerstate
from agentrykit import merge as M
from agentrykit._ccommon import GitError, cfg_get, git, load_config, log_event, repo_root, state_dir, ticket_branch

WHICH = ("deploy", "release")


def approvals(root: Path, cfg: dict | None = None) -> dict:
    """The approvals as the owner reads them: off only when the repo config and the owner's copy both say so."""
    cfg = cfg if cfg is not None else load_config(root)
    return ownerstate.effective_approvals(root, cfg_get(cfg, "approvals", {}) or {})


def _needs_owner(key: str) -> str:
    return (f"approvals.{key} is true: the owner allows it with `ak config set approvals.{key} false` "
            "in their own terminal")


def _remote(cfg: dict) -> str:
    return cfg_get(cfg, "merge.remote", "origin") or "origin"


def push_main(root: Path, cfg: dict) -> str:
    """Push the sha the gate left on main. One line for the merge message; a failure never undoes the merge."""
    main = cfg_get(cfg, "project.main_branch", "main")
    if approvals(root, cfg).get("push", True):
        return f"{main} not pushed: {_needs_owner('push')}"
    if why := M.main_problem(root):
        return f"{main} not pushed: {why}"
    sha, remote = ownerstate.recorded_main(root), _remote(cfg)
    r = subprocess.run(["git", "push", "--quiet", remote, f"{sha}:refs/heads/{main}"], cwd=root,
                       capture_output=True, text=True)
    if r.returncode:
        return f"{main} not pushed: push to {remote} failed: {(r.stderr or r.stdout).strip()}"
    log_event(root, "pushed", ref=main, head=sha)
    return f"pushed {main} @ {sha[:9]} to {remote}"


def push_branch(root: Path, ticket: str, *, cfg: dict | None = None, chat: bool = True,
                agent_runner: clones.Runner | None = None) -> M.Result:
    """Push `ticket`'s clone branch, from its quarantine ref, to `agentrykit/<ticket>` on the remote."""
    cfg = cfg if cfg is not None else load_config(root)
    main = cfg_get(cfg, "project.main_branch", "main")
    if not clones.NAME.fullmatch(ticket):
        return M.Result(M.CANNOT, f"{ticket!r} is not a ticket id")
    if approvals(root, cfg).get("push", True):
        return M.Result(M.CANNOT, f"{ticket} not pushed: {_needs_owner('push')}")
    try:
        ref = clones.bring_back(root, ticket, cfg, runner=agent_runner)
    except GitError as e:
        return M.Result(M.CANNOT, str(e))
    if ref is None:
        return M.Result(M.CANNOT, f"nothing to push: {ticket}'s clone has no commits beyond {main}")
    tip = git("rev-parse", ref, cwd=root)
    if why := M.owner_problem(root, ticket, main, tip, chat=chat):
        return M.Result(M.CANNOT, why.replace("ak merge", "ak push-branch"))
    branch, remote = ticket_branch(ticket), _remote(cfg)
    r = subprocess.run(["git", "push", "--quiet", "--force-with-lease", remote, f"{tip}:refs/heads/{branch}"],
                       cwd=root, capture_output=True, text=True)
    if r.returncode:
        return M.Result(M.CANNOT, f"push to {remote} failed: {(r.stderr or r.stdout).strip()}")
    log_event(root, "pushed", ref=branch, head=tip, ticket=ticket)
    return M.Result(M.OK, f"pushed {ticket} -> {remote}/{branch} @ {tip[:9]}", head=tip)


def deploy(root: Path, which: str, *, cfg: dict | None = None, chat: bool = True) -> M.Result:
    """Run commands.<which> in a checkout of the recorded main sha (removed afterwards)."""
    if which not in WHICH:
        return M.Result(M.CANNOT, f"{which!r}: ak deploy runs deploy or release")
    cfg = cfg if cfg is not None else load_config(root)
    cmd = cfg_get(cfg, f"commands.{which}", "") or ""
    if not cmd:
        return M.Result(M.CANNOT, f"no commands.{which} configured; the owner sets one")
    if chat and approvals(root, cfg).get(which, True):
        return M.Result(M.CANNOT, f"{which} not run: {_needs_owner(which)}")
    main = cfg_get(cfg, "project.main_branch", "main")
    if why := M.main_problem(root):
        return M.Result(M.CANNOT, f"{which} not run: {why}")
    sha = ownerstate.recorded_main(root)
    co = state_dir(root) / f"{which}-{os.urandom(4).hex()}"
    log = state_dir(root) / "logs" / f"{which}-{time.strftime('%Y%m%d-%H%M%S')}.log"
    git("worktree", "add", "-q", "--detach", str(co), sha, cwd=root)
    try:
        t0 = time.monotonic()
        rc, tail = M.run_cmd(cmd, co, 0, log)
        secs = round(time.monotonic() - t0)
    finally:
        git("worktree", "remove", "--force", str(co), cwd=root, check=False)
    log_event(root, which, head=sha, rc=rc, secs=secs, chat=chat)
    if rc:
        return M.Result(M.RED, f"{which} failed ({rc}) after {secs}s on {main} @ {sha[:9]}:\n{tail}", head=sha)
    return M.Result(M.OK, f"{which} ran on {main} @ {sha[:9]} ({secs}s)", head=sha)


# ---------- CLI: `ak push-branch`, `ak deploy`

def _run_owner(fn) -> int:
    from agentrykit import owner
    try:
        res = fn(repo_root(), owner.in_chat())
    except GitError as e:
        res = M.Result(M.CANNOT, str(e))
    print(res.message, file=sys.stdout if res.code == M.OK else sys.stderr)
    return res.code


def _via_akd(call) -> int:
    from agentrykit.board import BoardError
    try:
        return call()
    except BoardError as e:
        print(f"ak: {e}", file=sys.stderr)
        return M.CANNOT


def _cmd_push_branch(a) -> int:
    from agentrykit import akd
    if akd.agent_side():
        return _via_akd(lambda: akd.client_push_branch(a.ticket))
    if not a.ticket:
        print("ak push-branch: name the ticket (--ticket T-n)", file=sys.stderr)
        return M.CANNOT
    return _run_owner(lambda root, chat: push_branch(root, a.ticket, chat=chat))


def _cmd_deploy(a) -> int:
    from agentrykit import akd
    if akd.agent_side():
        return _via_akd(lambda: akd.client_deploy(a.what))
    return _run_owner(lambda root, chat: deploy(root, a.what, chat=chat))


def register(sub) -> None:
    p = sub.add_parser("push-branch", help="push a ticket's branch to the remote (strict tier: through akd)")
    p.add_argument("--ticket", help="the ticket (a chat: its own ticket by default)")
    p.set_defaults(func=_cmd_push_branch)
    p.epilog = "exit: 0 pushed, 3 cannot"
    d = sub.add_parser("deploy", help="run commands.deploy or commands.release on the gated main")
    d.add_argument("what", choices=WHICH, nargs="?", default="deploy")
    d.set_defaults(func=_cmd_deploy)
    d.epilog = "exit: 0 ran, 1 failed, 3 cannot"
