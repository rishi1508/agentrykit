"""Strict tier: an agent mirror and one clone per ticket, moved only by bundles.

Git worktrees share the main `.git`, so in the strict tier a worker never gets one. Instead:

- the **agent mirror** `~ak-agent/repos/<project-id>.git` is a bare repo owned by `ak-agent`. The owner refreshes it
  from a **bundle** of main (incremental when the mirror's main is one of main's ancestors) written to
  `/var/lib/agentrykit/<owner>/xfer/`, and the agent fetches it;
- a **ticket clone** `~ak-agent/clones/<project-id>/<ticket>` is `git clone --shared <mirror>` on branch
  `agentrykit/<ticket>`, owned by `ak-agent`; `commands.worktree_setup` (trusted by the owner, read from main's
  config by the owner) runs in it as `ak-agent`;
- **coming back**: the agent writes a bundle of the branch into a file the owner made for it, the owner runs
  `git bundle verify` and fetches it into the quarantine ref `refs/agentrykit/incoming/<ticket>` of the main repo.

The owner's git never runs inside an agent-written repo (it would honour that repo's config: `core.fsmonitor`,
hooks): every agent-side step goes through `sudo -n -u ak-agent /opt/agentrykit/libexec/ak-agent-entry repo
<verb> …`, the one program the strict sudoers file lets the owner run as the agent. The owner reads only bundle
files and the agent's short stdout.
"""
from __future__ import annotations

import grp
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Callable

from agentrykit import strict_setup as SS
from agentrykit._ccommon import GitError, cfg_get, git, ticket_branch

AGENT_HOME = SS.AGENT_HOME
STATE_BASE = SS.STATE_BASE
ENTRY = ["sudo", "-n", "-u", SS.AGENT, f"{SS.LIBEXEC}/ak-agent-entry", "repo"]
INCOMING = "refs/agentrykit/incoming/"
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")       # project ids, tickets, branch names: no '/', no '.'
SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
NEED_FULL = 3                                                # the agent's mirror lacks the bundle's base
DIRTY = 4


class CloneError(GitError):
    pass


# ---------- paths (the same on both sides; the owner only ever builds the strings) ----------

def mirror_path(pid: str) -> Path:
    return Path(AGENT_HOME) / "repos" / f"{pid}.git"


def clone_base(pid: str) -> Path:
    return Path(AGENT_HOME) / "clones" / pid


def clone_path(pid: str, ticket: str) -> Path:
    return clone_base(pid) / ticket


def is_clone_path(p: str | os.PathLike) -> bool:
    """Is `p` inside some ticket clone? (No filesystem access: the owner may not be able to look.)"""
    base = os.path.normpath(os.path.join(AGENT_HOME, "clones"))
    return os.path.normpath(str(p)).startswith(base + os.sep)


def xfer_dir() -> Path:
    import pwd
    return Path(STATE_BASE) / pwd.getpwuid(os.getuid()).pw_name / "xfer"


def project(root: Path) -> str:
    from agentrykit import util
    return util.project_id(root)


# ---------- owner side ----------

Runner = Callable[[list[str]], subprocess.CompletedProcess]


def run_agent(args: list[str]) -> subprocess.CompletedProcess:
    """One agent-side verb through sudo and the root-owned entry. No stdin, so sudo's use_pty finds no terminal."""
    return subprocess.run(ENTRY + args, stdin=subprocess.DEVNULL, capture_output=True, text=True)


def _out(r: subprocess.CompletedProcess) -> str:
    return (r.stdout or "").replace("\r", "").strip()


def _ask(runner: Runner, args: list[str], *, ok=(0,)) -> subprocess.CompletedProcess:
    r = (runner or run_agent)(args)
    if r.returncode not in ok:
        why = ((r.stderr or "").replace("\r", "").strip().splitlines() or [f"exit {r.returncode}"])[-1]
        raise CloneError(f"agent {args[0]}: {why}")
    return r


def _share(path: Path) -> None:
    """Group ak-agents may read it (the xfer dir is not setgid, so a new file has the owner's group)."""
    try:
        os.chown(path, -1, grp.getgrnam(SS.GROUP).gr_gid)
    except (KeyError, PermissionError):
        pass


def refresh_mirror(root: Path, cfg: dict, *, runner: Runner | None = None, tag: str = "") -> str:
    """Bring the agent mirror's main up to the main repo's main; returns main's sha. `tag` names the bundle file
    (the gate's mirror, agentrykit/strict_merge.py, is refreshed the same way with its own runner)."""
    pid, main = project(root), cfg_get(cfg, "project.main_branch", "main")
    tip = git("rev-parse", f"refs/heads/{main}", cwd=root)
    have = _out(_ask(runner, ["head", pid, main]))
    if have == tip:
        return tip
    base = have if SHA.fullmatch(have) and subprocess.run(
        ["git", "merge-base", "--is-ancestor", have, tip], cwd=root, capture_output=True).returncode == 0 else ""
    xfer = xfer_dir()
    for attempt in ((base, "") if base else ("",)):
        f = xfer / f"{pid}{tag}.bundle"
        f.unlink(missing_ok=True)
        old = os.umask(0o027)
        try:
            git("bundle", "create", "-q", str(f), main, *([f"^{attempt}"] if attempt else []), cwd=root)
        finally:
            os.umask(old)
        _share(f)
        r = (runner or run_agent)(["fetch", pid, main, str(f)])
        f.unlink(missing_ok=True)
        if r.returncode == 0:
            return tip
        if r.returncode != NEED_FULL:
            _ask(lambda a, r=r: r, ["fetch"])
    raise CloneError("agent fetch: the mirror would not take a full bundle of main")


def find(root: Path, ticket: str, *, runner: Runner | None = None) -> dict | None:
    for c in list_clones(root, runner=runner):
        if c.get("ticket") == ticket:
            return c
    return None


def list_clones(root: Path, *, runner: Runner | None = None) -> list[dict]:
    try:
        rows = json.loads(_out(_ask(runner, ["list", project(root)])) or "[]")
    except ValueError:
        raise CloneError("agent list: not JSON") from None
    return [r for r in rows if isinstance(r, dict) and NAME.fullmatch(str(r.get("ticket", "")))]


def new(root: Path, ticket: str, *, cfg: dict, setup: bool = True, runner: Runner | None = None,
        log_dir: Path | None = None) -> Path:
    """The ticket's clone (made now, or the one it already has). Refreshes the mirror first, so a new clone starts
    on today's main."""
    if not NAME.fullmatch(ticket):
        raise CloneError(f"{ticket!r} cannot name a clone (letters, digits, - and _ only)")
    pid, main = project(root), cfg_get(cfg, "project.main_branch", "main")
    refresh_mirror(root, cfg, runner=runner)
    r = _ask(runner, ["clone", pid, ticket, main])
    path = clone_path(pid, ticket)
    made = _out(r) == "new"
    cmd = cfg_get(cfg, "commands.worktree_setup", "") or ""
    from agentrykit import trust
    if made and setup and cmd and not trust.allowed(root, cfg, "commands.worktree_setup"):
        print(f"ak wt: setup not run: {trust.refusal('commands.worktree_setup')}", file=sys.stderr)
    elif made and setup and cmd:
        r = (runner or run_agent)(["setup", pid, ticket, "--", cmd])
        if log_dir is not None:
            log_dir.mkdir(parents=True, exist_ok=True)
            (log_dir / f"wt-setup-{ticket}.log").write_text((r.stdout or "") + (r.stderr or ""))
        if r.returncode != 0:
            tail = "".join(((r.stdout or "") + (r.stderr or "")).splitlines(keepends=True)[-5:])
            print(f"ak wt: setup command failed ({r.returncode}) as {SS.AGENT}: {cmd}\n{tail}", file=sys.stderr)
    return path


def remove(root: Path, ticket: str, *, force: bool = False, runner: Runner | None = None) -> str:
    pid = project(root)
    r = (runner or run_agent)(["rm", pid, ticket, *(["--force"] if force else [])])
    if r.returncode == DIRTY:
        raise CloneError(f"{clone_path(pid, ticket)} has uncommitted changes (use --force to drop them)")
    _ask(lambda a: r, ["rm"])
    return _out(r) or "none"


def status(root: Path, ticket: str, *, runner: Runner | None = None) -> str:
    """`git status --porcelain -z --untracked-files=all` of the clone, as the agent sees it."""
    return (_ask(runner, ["status", project(root), ticket]).stdout or "").replace("\r", "")


def commit(root: Path, ticket: str, message: str, paths: list[str], *, runner: Runner | None = None) -> None:
    _ask(runner, ["commit", project(root), ticket, message, "--", *paths])


def bring_back(root: Path, ticket: str, cfg: dict, *, runner: Runner | None = None) -> str | None:
    """The clone's branch, fetched from a verified bundle into refs/agentrykit/incoming/<ticket>; returns that
    ref, or None when the branch has nothing of its own."""
    pid, main = project(root), cfg_get(cfg, "project.main_branch", "main")
    ahead = _out(_ask(runner, ["ahead", pid, ticket, main]))
    if not ahead.isdigit():
        raise CloneError(f"agent ahead: {ahead[:60]!r}")
    if int(ahead) == 0:
        return None
    xfer = xfer_dir()
    fd, name = tempfile.mkstemp(prefix=f"{pid}-{ticket}-", suffix=".bundle", dir=xfer)
    os.close(fd)
    f = Path(name)
    try:
        os.chmod(f, 0o660)       # the agent writes into this file; it cannot make or replace one in xfer/
        _share(f)
        _ask(runner, ["bundle", pid, ticket, main, str(f)])
        v = subprocess.run(["git", "bundle", "verify", "-q", str(f)], cwd=root, capture_output=True, text=True)
        if v.returncode != 0:
            raise CloneError(f"the bundle from {ticket}'s clone does not verify: {v.stderr.strip()[-200:]}")
        ref = INCOMING + ticket
        git("fetch", "-q", "--no-tags", "--no-write-fetch-head", str(f),
            f"+refs/heads/{ticket_branch(ticket)}:{ref}", cwd=root)
        return ref
    finally:
        f.unlink(missing_ok=True)


def seed(root: Path, cfg: dict, ticket: str, *, runner: Runner | None = None) -> None:
    """`ak strict on`: put a worktree-era ticket branch into the agent mirror, so the ticket's clone
    resumes on it. Call refresh_mirror first: the incremental bundle leans on main being in the mirror."""
    if not NAME.fullmatch(ticket):
        raise CloneError(f"{ticket!r} cannot name a clone (letters, digits, - and _ only)")
    pid, main, br = project(root), cfg_get(cfg, "project.main_branch", "main"), ticket_branch(ticket)
    for exclude in ([f"^{main}"], []):
        f = xfer_dir() / f"{pid}-{ticket}.seed.bundle"
        f.unlink(missing_ok=True)
        old = os.umask(0o027)
        try:
            git("bundle", "create", "-q", str(f), br, *exclude, cwd=root)
        finally:
            os.umask(old)
        _share(f)
        r = (runner or run_agent)(["seed", pid, ticket, str(f)])
        f.unlink(missing_ok=True)
        if r.returncode == 0:
            return
        if r.returncode != NEED_FULL:
            _ask(lambda a, r=r: r, ["seed"])
    raise CloneError(f"agent seed: the mirror would not take {br}")


# ---------- agent side (`ak-agent-entry repo <verb> …`, runs as ak-agent) ----------

def _git(*args: str, cwd: Path | str | None = None, check: bool = True) -> subprocess.CompletedProcess:
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, stdin=subprocess.DEVNULL)
    if check and r.returncode != 0:
        raise CloneError(((r.stderr or r.stdout).strip().splitlines() or [f"git {args[0]} failed"])[-1])
    return r


def _clone_of(pid: str, ticket: str) -> Path:
    p = clone_path(pid, ticket)
    if not (p / ".git").is_dir():
        raise CloneError(f"no clone for {ticket}")
    return p


# verb: (arguments before `--`, how many of the first ones are names)
ARITY = {"head": (2, 2), "fetch": (3, 2), "clone": (3, 3), "setup": (2, 2), "status": (2, 2), "commit": (3, 2),
         "ahead": (3, 3), "bundle": (4, 3), "rm": (2, 2), "list": (1, 1), "seed": (3, 2)}


def agent_main(args: list[str]) -> int:
    """The agent-side verbs. Every name is checked (no '/', no '..'), so no verb reaches outside ~/repos and
    ~/clones; the only command run is `setup`'s, which comes from the owner."""
    verb, rest = (args[0], args[1:]) if args else ("", [])
    sep = rest.index("--") if "--" in rest else len(rest)
    names, tail = rest[:sep], rest[sep + 1:]
    if verb not in ARITY:
        print(f"ak-agent-entry repo: unknown verb {verb!r}", file=sys.stderr)
        return 2
    if verb == "rm" and names[2:] == ["--force"]:
        names, force = names[:2], True
    else:
        force = False
    count, plain = ARITY[verb]
    if len(names) != count or not all(NAME.fullmatch(n) for n in names[:plain]):
        print(f"ak-agent-entry repo {verb}: bad arguments", file=sys.stderr)
        return 2
    try:
        return _VERBS[verb](names, tail, force)
    except CloneError as e:
        print(f"ak-agent-entry repo {verb}: {e}", file=sys.stderr)
        return 1


def _v_head(n, tail, force) -> int:
    return mirror_head(mirror_path(n[0]), n[1])


def _v_fetch(n, tail, force) -> int:
    return mirror_fetch(mirror_path(n[0]), n[1], n[2])


def mirror_head(m: Path, main: str) -> int:
    """Print the mirror's main (empty when it has none). Also the gate user's verb."""
    if m.is_dir():
        r = _git("rev-parse", "--verify", "-q", f"refs/heads/{main}", cwd=m, check=False)
        print(r.stdout.strip() if r.returncode == 0 else "")
    return 0


def mirror_fetch(m: Path, main: str, bundle: str) -> int:
    """Fetch main from an owner-made bundle into the bare mirror `m` (made on first use)."""
    if not (bundle.startswith("/") and bundle.endswith(".bundle")):
        raise CloneError("the bundle must be an absolute *.bundle path")
    if not m.is_dir():
        m.parent.mkdir(parents=True, exist_ok=True)
        _git("init", "-q", "--bare", str(m))
    if _git("bundle", "verify", "-q", bundle, cwd=m, check=False).returncode != 0:
        print("the mirror lacks this bundle's base; send a full one", file=sys.stderr)
        return NEED_FULL
    _git("fetch", "-q", "--no-tags", bundle, f"+refs/heads/{main}:refs/heads/{main}", cwd=m)
    return 0


def identity(repo: Path, who: str) -> None:
    """ak-agent and ak-gate have no ~/.gitconfig, so `git commit` in their checkouts stopped at "Author
    identity unknown". The checkout gets `agentrykit <who>` unless a gitconfig the user can read already names one."""
    for key, value in (("user.name", f"agentrykit {who}"), ("user.email", f"ak-{who}@agentrykit.invalid")):
        if _git("config", key, cwd=repo, check=False).returncode != 0:
            _git("config", key, value, cwd=repo)


def _v_clone(n, tail, force) -> int:
    pid, ticket, main = n
    p = clone_path(pid, ticket)
    if (p / ".git").is_dir():
        identity(p, "agent")      # an older clone has none
        print("have")
        return 0
    if p.exists():
        shutil.rmtree(p)          # a clone that died half made
    p.parent.mkdir(parents=True, exist_ok=True)
    _git("clone", "-q", "--shared", "--no-checkout", str(mirror_path(pid)), str(p))
    br = ticket_branch(ticket)
    seeded = _git("rev-parse", "--verify", "-q", f"refs/remotes/origin/{br}", cwd=p, check=False).returncode == 0
    _git("checkout", "-q", "-b", br, f"origin/{br}" if seeded else f"origin/{main}", cwd=p)   # resume
    identity(p, "agent")
    print("new")
    return 0


def _v_setup(n, tail, force) -> int:
    p = _clone_of(*n)
    if len(tail) != 1:
        raise CloneError("setup takes one command after --")
    r = subprocess.run(tail[0], shell=True, cwd=p, stdin=subprocess.DEVNULL, capture_output=True, text=True)
    sys.stdout.write(r.stdout + r.stderr)
    return r.returncode


def _v_status(n, tail, force) -> int:
    sys.stdout.write(_git("status", "--porcelain", "-z", "--untracked-files=all", cwd=_clone_of(*n)).stdout)
    return 0


def _v_commit(n, tail, force) -> int:
    p = _clone_of(*n[:2])
    if tail:
        _git("add", "-A", "--", *tail, cwd=p)
    if _git("diff", "--cached", "--quiet", cwd=p, check=False).returncode != 0:
        _git("commit", "-q", "--no-verify", "-m", n[2], cwd=p)
    return 0


def _v_ahead(n, tail, force) -> int:
    pid, ticket, main = n
    p = _clone_of(pid, ticket)
    print(_git("rev-list", "--count", f"origin/{main}..refs/heads/{ticket_branch(ticket)}", cwd=p).stdout.strip())
    return 0


def _v_bundle(n, tail, force) -> int:
    pid, ticket, main, out = n
    p = _clone_of(pid, ticket)
    if not (out.startswith("/") and out.endswith(".bundle") and os.path.isfile(out)):
        raise CloneError("the bundle file must exist (the owner makes it)")
    with open(out, "r+b") as fh:          # an existing file only: no new names in the owner's xfer dir
        fh.truncate(0)
        r = subprocess.run(["git", "bundle", "create", "-q", "-", ticket_branch(ticket), f"^origin/{main}"],
                           cwd=p, stdout=fh, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL)
    if r.returncode != 0:
        raise CloneError(r.stderr.decode(errors="replace").strip()[-200:] or "git bundle failed")
    return 0


def _v_rm(n, tail, force) -> int:
    p = clone_path(*n)
    if not p.exists():
        print("none")
        return 0
    if not force and (p / ".git").is_dir() and _git("status", "--porcelain", cwd=p, check=False).stdout.strip():
        print(f"{p} has uncommitted changes", file=sys.stderr)
        return DIRTY
    shutil.rmtree(p)
    print(p)
    return 0


def _v_seed(n, tail, force) -> int:
    """A ticket branch from an owner-made bundle into the mirror (`ak strict on`: the ticket resumes there)."""
    pid, ticket, bundle = n
    if not (bundle.startswith("/") and bundle.endswith(".bundle")):
        raise CloneError("the bundle must be an absolute *.bundle path")
    m = mirror_path(pid)
    if not m.is_dir():
        raise CloneError("no mirror yet (the owner refreshes it first)")
    if _git("bundle", "verify", "-q", bundle, cwd=m, check=False).returncode != 0:
        print("the mirror lacks this bundle's base; send a full one", file=sys.stderr)
        return NEED_FULL
    br = ticket_branch(ticket)
    _git("fetch", "-q", "--no-tags", bundle, f"+refs/heads/{br}:refs/heads/{br}", cwd=m)
    return 0


def _v_list(n, tail, force) -> int:
    rows = []
    base = clone_base(n[0])
    for p in sorted(base.iterdir()) if base.is_dir() else ():
        if not (NAME.fullmatch(p.name) and (p / ".git").is_dir()):
            continue
        br = _git("rev-parse", "--abbrev-ref", "HEAD", cwd=p, check=False).stdout.strip()
        dirty = bool(_git("status", "--porcelain", cwd=p, check=False).stdout.strip())
        rows.append({"ticket": p.name, "branch": br, "path": str(p), "dirty": dirty})
    print(json.dumps(rows))
    return 0


_VERBS = {"head": _v_head, "fetch": _v_fetch, "clone": _v_clone, "setup": _v_setup, "status": _v_status,
          "commit": _v_commit, "ahead": _v_ahead, "bundle": _v_bundle, "rm": _v_rm, "list": _v_list,
          "seed": _v_seed}
