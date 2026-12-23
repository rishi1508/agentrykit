"""`ak wt new|rm|list|prune`: one git worktree per ticket, on branch agentrykit/<ticket>.

Worktrees live in `worktree.dir` (default: <repo>/../<repo-name>-wt/). `new` runs
`commands.worktree_setup` inside the fresh worktree (e.g. `npm ci`). `prune` removes only
worktrees that are merged into main, clean, idle for `worktree.prune_idle_hours`, and not
any running process's current directory.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

from agentrykit._ccommon import (BRANCH_PREFIX, GitError, cfg_get, git, load_config, log_event,
                                 repo_root, state_dir, ticket_branch)


def wt_base(root: Path, cfg: dict) -> Path:
    d = cfg_get(cfg, "worktree.dir", "") or ""
    if d:
        p = Path(os.path.expanduser(d))
        return (p if p.is_absolute() else (root / p)).resolve()
    return root.parent / f"{root.name}-wt"


def wt_path(root: Path, cfg: dict, ticket: str) -> Path:
    return wt_base(root, cfg) / ticket.replace("/", "-")


def list_worktrees(root: Path) -> list[dict]:
    out, cur = [], {}
    for line in git("worktree", "list", "--porcelain", cwd=root).splitlines() + [""]:
        if not line:
            if cur:
                out.append(cur)
            cur = {}
            continue
        k, _, v = line.partition(" ")
        if k == "worktree":
            cur["path"] = v
        elif k == "branch":
            cur["branch"] = v.removeprefix("refs/heads/")
        elif k == "HEAD":
            cur["head"] = v
        elif k in ("detached", "locked", "prunable", "bare"):
            cur[k] = True
    return out


def find_for_ticket(root: Path, ticket: str) -> dict | None:
    br = ticket_branch(ticket)
    for w in list_worktrees(root):
        if w.get("branch") == br:
            return w
    return None


def is_dirty(path: str | Path) -> bool:
    return bool(git("status", "--porcelain", "--untracked-files=normal", cwd=path))


def is_merged(root: Path, branch: str, main: str) -> bool:
    r = subprocess.run(["git", "merge-base", "--is-ancestor", branch, main], cwd=root)
    return r.returncode == 0


def strict_clones() -> bool:
    """Strict tier: tickets get clones made as ak-agent (agentrykit/clones.py), not
    worktrees of the main .git."""
    from agentrykit import strict
    return strict.tier() == strict.STRICT


def _agent_refusal() -> str:
    from agentrykit import strict
    return ("in the strict tier the owner's side makes ticket clones (dispatch, `ak wt` in the owner's terminal); "
            f"{strict.AGENT_USER} cannot") if strict.is_agent_user() else ""


def new(root: Path, ticket: str, *, base: str | None = None, cfg: dict | None = None,
        setup: bool = True) -> Path:
    cfg = cfg if cfg is not None else load_config(root)
    if strict_clones():
        if _agent_refusal():
            raise GitError(_agent_refusal())
        if base:
            raise GitError("--base is not available for ticket clones (they start on main)")
        from agentrykit import clones
        return clones.new(root, ticket, cfg=cfg, setup=setup, log_dir=state_dir(root) / "logs")
    return new_worktree(root, ticket, base=base, cfg=cfg, setup=setup)


def new_worktree(root: Path, ticket: str, *, base: str | None = None, cfg: dict | None = None,
                 setup: bool = True) -> Path:
    """A git worktree of the main repo, whatever the tier (the owner's own checkout of a ticket branch)."""
    cfg = cfg if cfg is not None else load_config(root)
    existing = find_for_ticket(root, ticket)
    if existing:
        return Path(existing["path"])
    main = base or cfg_get(cfg, "project.main_branch", "main")
    path = wt_path(root, cfg, ticket)
    path.parent.mkdir(parents=True, exist_ok=True)
    br = ticket_branch(ticket)
    have = subprocess.run(["git", "show-ref", "--verify", "--quiet", f"refs/heads/{br}"], cwd=root).returncode == 0
    if have:
        git("worktree", "add", str(path), br, cwd=root)
    else:
        git("worktree", "add", "-b", br, str(path), main, cwd=root)
    cmd = cfg_get(cfg, "commands.worktree_setup", "") or ""
    from agentrykit import trust
    if setup and cmd and not trust.allowed(root, cfg, "commands.worktree_setup"):
        print(f"ak wt: setup not run: {trust.refusal('commands.worktree_setup')}", file=sys.stderr)
    elif setup and cmd:
        # its output (npm's warnings and progress bars) goes to a log, not over `ak up` / `ak do`
        log = state_dir(root) / "logs" / f"wt-setup-{ticket}.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("w") as fh:
            r = subprocess.run(cmd, shell=True, cwd=path, stdout=fh, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        if r.returncode != 0:
            tail = "".join(log.read_text(errors="replace").splitlines(keepends=True)[-5:])
            print(f"ak wt: setup command failed ({r.returncode}): {cmd}\n{tail}(full output: {log})", file=sys.stderr)
    log_event(root, "wt_new", ticket=ticket, path=str(path))
    return path


def remove(root: Path, ticket: str, *, force: bool = False, cfg: dict | None = None) -> str:
    cfg = cfg if cfg is not None else load_config(root)
    if strict_clones():
        if _agent_refusal():
            raise GitError(_agent_refusal())
        from agentrykit import clones
        return clones.remove(root, ticket, force=force)
    return remove_worktree(root, ticket, force=force, cfg=cfg)


def remove_worktree(root: Path, ticket: str, *, force: bool = False, cfg: dict | None = None) -> str:
    cfg = cfg if cfg is not None else load_config(root)
    w = find_for_ticket(root, ticket)
    if not w:
        return "none"
    if not force and is_dirty(w["path"]):
        raise GitError(f"{w['path']} has uncommitted changes (use --force to drop them)")
    git("worktree", "remove", *(["--force"] if force else []), w["path"], cwd=root)
    br = w.get("branch", "")
    main = cfg_get(cfg, "project.main_branch", "main")
    if br.startswith(BRANCH_PREFIX) and is_merged(root, br, main):
        git("branch", "-d", br, cwd=root, check=False)
    log_event(root, "wt_rm", ticket=ticket, path=w["path"])
    return w["path"]


def _cwds_in_use() -> set[str]:
    """Current directories of running processes we may inspect (Linux /proc; elsewhere empty)."""
    out = set()
    proc = Path("/proc")
    if not proc.is_dir():
        return out
    for d in proc.iterdir():
        if d.name.isdigit():
            try:
                out.add(os.readlink(d / "cwd"))
            except OSError:
                continue
    return out


def _last_activity(path: Path) -> float:
    latest = 0.0
    for p in [path, *path.glob("*")]:
        try:
            latest = max(latest, p.stat().st_mtime)
        except OSError:
            continue
    return latest


def prune(root: Path, *, cfg: dict | None = None, dry_run: bool = False,
          idle_hours: float | None = None, cwds: set[str] | None = None) -> list[tuple[str, str]]:
    """Return [(path, action-or-reason)] for every managed worktree."""
    cfg = cfg if cfg is not None else load_config(root)
    main = cfg_get(cfg, "project.main_branch", "main")
    idle_h = float(idle_hours if idle_hours is not None else cfg_get(cfg, "worktree.prune_idle_hours", 24))
    cwds = _cwds_in_use() if cwds is None else cwds
    res = []
    for w in list_worktrees(root):
        br = w.get("branch", "")
        if not br.startswith(BRANCH_PREFIX):
            continue
        path = Path(w["path"])
        if not path.exists():
            if not dry_run:
                git("worktree", "prune", cwd=root, check=False)
            res.append((str(path), "pruned (missing)"))
            continue
        if not is_merged(root, br, main):
            res.append((str(path), "keep: not merged"))
        elif is_dirty(path):
            res.append((str(path), "keep: uncommitted changes"))
        elif time.time() - _last_activity(path) < idle_h * 3600:
            res.append((str(path), f"keep: active in the last {idle_h:g} h"))
        elif any(c == str(path) or c.startswith(str(path) + os.sep) for c in cwds):
            res.append((str(path), "keep: a process is working in it"))
        else:
            if not dry_run:
                git("worktree", "remove", str(path), cwd=root)
                git("branch", "-d", br, cwd=root, check=False)
            res.append((str(path), "would remove" if dry_run else "removed"))
    return res


def _known_ticket(root: Path, ticket: str) -> str:
    """The ticket's id when it is on this project's board (live or archived), else a GitError: `ak wt new T-9`
    for a ticket that does not exist made a worktree nobody would ever use or clean up."""
    from agentrykit import board as B
    if "/" in ticket:              # a plain branch name, not a ticket
        return ticket
    try:
        tid = B.norm_id(ticket)
        B.board_for(root).get(tid)
    except B.BoardError:
        raise GitError(f"no ticket {ticket} on this project's board (ak list --all)") from None
    return tid


def has_own_commits(root: Path, branch: str) -> bool:
    """Has anything been committed on `branch` since it was made? A fresh worktree's branch sits on main's
    commit, so "merged" alone would call it merged (it is "fresh")."""
    r = subprocess.run(["git", "reflog", "show", "--format=%H", f"refs/heads/{branch}", "--"], cwd=root,
                       capture_output=True, text=True)
    return r.returncode != 0 or len(r.stdout.split()) != 1     # no reflog: we cannot tell, so not "fresh"


def _cmd_new(a) -> int:
    root = repo_root()
    try:
        a.ticket = _known_ticket(root, a.ticket)
        p = new(root, a.ticket, base=a.base, setup=not a.no_setup)
    except GitError as e:
        print(f"ak wt: {e}", file=sys.stderr)
        return 1
    print(p)
    return 0


def _cmd_rm(a) -> int:
    try:
        root = repo_root()
        known = find_for_ticket(root, a.ticket) if not strict_clones() else None
        a.ticket = _known_ticket(root, a.ticket) if not known else a.ticket
        p = remove(root, a.ticket, force=a.force)
    except GitError as e:
        print(f"ak wt: {e}", file=sys.stderr)
        return 1
    print("no worktree for " + a.ticket if p == "none" else f"removed {p}")
    return 0


def _cmd_list(a) -> int:
    root = repo_root()
    if strict_clones():
        return _list_clones(root, a)
    cfg = load_config(root)
    main = cfg_get(cfg, "project.main_branch", "main")
    rows = []
    for w in list_worktrees(root):
        br = w.get("branch", "")
        if not a.all and not br.startswith(BRANCH_PREFIX):
            continue
        exists = Path(w["path"]).exists()
        fresh = bool(br) and not has_own_commits(root, br)
        rows.append({
            "ticket": br.removeprefix(BRANCH_PREFIX) if br.startswith(BRANCH_PREFIX) else "",
            "branch": br or "(detached)", "path": w["path"],
            "dirty": exists and is_dirty(w["path"]),
            "fresh": fresh, "merged": bool(br) and not fresh and is_merged(root, br, main), "missing": not exists,
        })
    if a.json:
        print(json.dumps(rows, indent=2))
        return 0
    for r in rows:
        flags = ",".join(k for k in ("fresh", "dirty", "merged", "missing") if r[k]) or "-"
        print(f"{r['ticket'] or r['branch']:14} {flags:14} {r['path']}")
    return 0


def _list_clones(root: Path, a) -> int:
    from agentrykit import clones
    try:
        rows = [{"ticket": c["ticket"], "branch": c.get("branch") or "(detached)", "path": c.get("path", ""),
                 "dirty": bool(c.get("dirty")), "clone": True} for c in clones.list_clones(root)]
    except GitError as e:
        print(f"ak wt: {e}", file=sys.stderr)
        return 1
    if a.json:
        print(json.dumps(rows, indent=2))
        return 0
    for r in rows:
        print(f"{r['ticket']:14} {'clone,dirty' if r['dirty'] else 'clone':14} {r['path']}")
    return 0


def _cmd_prune(a) -> int:
    if strict_clones():
        print("ak wt prune: ticket clones are removed with `ak wt rm <ticket>` in the strict tier", file=sys.stderr)
        return 1
    for path, what in prune(repo_root(), dry_run=a.dry_run):
        print(f"{what:34} {path}")
    return 0


def register(sub) -> None:
    p = sub.add_parser("wt", help="per-ticket git worktrees (new, rm, list, prune)")
    ss = p.add_subparsers(dest="wt_cmd", metavar="<new|rm|list|prune>")
    n = ss.add_parser("new", help="create the ticket's worktree and run the setup command")
    n.add_argument("ticket")
    n.add_argument("--base", default=None, help="start point (default: main branch)")
    n.add_argument("--no-setup", action="store_true")
    n.set_defaults(func=_cmd_new)
    r = ss.add_parser("rm", help="remove the ticket's worktree (refuses if dirty)")
    r.add_argument("ticket")
    r.add_argument("--force", action="store_true")
    r.set_defaults(func=_cmd_rm)
    lst = ss.add_parser("list", help="ticket worktrees with dirty/merged flags")
    lst.add_argument("--all", action="store_true", help="include non-ticket worktrees")
    lst.add_argument("--json", action="store_true")
    lst.set_defaults(func=_cmd_list)
    pr = ss.add_parser("prune", help="remove merged, clean, idle, unused worktrees")
    pr.add_argument("--dry-run", action="store_true")
    pr.set_defaults(func=_cmd_prune)
    p.set_defaults(func=lambda a: (p.print_help(), 0)[1])
