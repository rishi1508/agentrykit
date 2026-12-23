"""The *contained* tier: same user, Claude Code's OS sandbox on
by default wherever it really works.

`launch.sandbox`:
- `auto` (default): on when the sandbox works on this machine (a real bwrap probe on Linux, Seatbelt on
  macOS), else off, and `ak doctor` says the project is *guard only* and why;
- `worktree`: always on; a machine without it refuses to start the chat;
- `off`: guard only.

When on, a chat's shell commands:
- cannot read the owner's `_owner/` and `_home/`, the usual credential files, or the Claude login;
  the chat's Read/Edit/Write tools get the same paths as permission deny rules;
- write only to their cwd, the project's state dir (`ak board`, until akd takes board writes) and the git
  paths `git_write_paths` allows, never the shared git dir as a whole (main's ref, config, hooks).
"""
from __future__ import annotations

import functools
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from . import util

CONTAINED, GUARD_ONLY = "contained", "guard only"      # strict.py's names

# Under HOME. Files and dirs that hold credentials; listed even when missing (they may appear later).
CREDENTIALS = (".ssh", ".gnupg", ".aws", ".azure", ".kube", ".docker", ".config/gcloud", ".config/gh",
               ".config/hub", ".password-store", ".local/share/keyrings", ".git-credentials", ".netrc",
               ".npmrc", ".pypirc", ".claude/.credentials.json")
_FILE_NAMES = {".git-credentials", ".netrc", ".npmrc", ".pypirc", ".credentials.json"}


@functools.lru_cache(maxsize=1)
def unavailable() -> str | None:
    """Why Claude Code's sandbox cannot run here, or None when it can (probed once per process)."""
    return probe()


def probe() -> str | None:
    """On Linux it really starts bwrap the way Claude Code does (own pid and network namespaces): an installed
    bwrap that cannot (hardened kernels, AppArmor, a container without user namespaces) is not a sandbox."""
    if sys.platform == "darwin":
        return None if os.path.exists("/usr/bin/sandbox-exec") else "sandbox-exec is missing"
    if not sys.platform.startswith("linux"):
        return f"no OS sandbox for {sys.platform}"
    missing = [x for x in ("bwrap", "socat") if not shutil.which(x)]
    if missing:
        return f"{' and '.join(missing)} not installed (apt install bubblewrap socat)"
    try:
        r = subprocess.run(["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
                            "--unshare-pid", "--unshare-net", "true"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"bwrap did not run: {e}"
    if r.returncode != 0:
        return "bwrap cannot start a sandbox here: " + ((r.stderr or "").strip().splitlines() or ["exit status"])[-1]
    return None


def mode(cfg: dict) -> str:
    return str(cfg.get("launch", {}).get("sandbox", "auto"))


def on(cfg: dict) -> bool:
    m = mode(cfg)
    return m == "worktree" or (m == "auto" and unavailable() is None)


def tier(cfg: dict) -> str:
    """This project's same-user tier (strict is strict.tier()'s to say)."""
    return CONTAINED if on(cfg) and unavailable() is None else GUARD_ONLY


def git_write_paths(cwd: Path, root: Path) -> tuple[list[str], list[str]]:
    """THE switch point between worktrees and ticket clones: (git paths a chat in `cwd` may write,
    git paths it may not write although they sit inside `cwd`).
    - in the strict tier, a ticket clone (agentrykit/clones.py): its own .git, whole, and no git is run to say
      so (the clone is another user's repo: the owner's git must not read its config);
    - a linked worktree: its own admin dir, the object store, and the kit's ticket branches' refs and logs
      (agentrykit/<ticket>); never main's ref, packed-refs, config, hooks or info;
    - a separate clone (ticket 6): its own git dir, whole;
    - the main checkout: nothing, and its .git is denied (it sits inside the writable cwd)."""
    from agentrykit import clones, strict
    if strict.tier() == strict.STRICT and clones.is_clone_path(cwd):
        return [str(Path(cwd) / ".git")], []
    r = util.run(["git", "-C", str(cwd), "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir"],
                 check=False)
    lines = r.stdout.split("\n") if r.returncode == 0 else []
    if len(lines) < 2 or not lines[0].strip():
        return [], []
    gd, common = Path(lines[0].strip()).resolve(), Path(lines[1].strip()).resolve()
    if gd != common:
        return [str(gd), str(common / "objects"), str(common / "refs" / "heads" / "agentrykit"),
                str(common / "logs" / "refs" / "heads" / "agentrykit")], []
    try:
        main = Path(root).resolve()
        same = Path(cwd).resolve() == main or gd == (main / ".git").resolve()
    except OSError:
        same = True
    return ([], [str(gd)]) if same else ([str(gd)], [])


def deny_paths(account: str = "") -> list[str]:
    """Paths no chat may read: the owner's state, the home's state, credentials, the Claude login."""
    kit = util.xdg_state_home() / util.APP
    home = Path(os.path.expanduser("~"))
    out = [str(kit / "_owner"), str(kit / "_home")] + [str(home / c) for c in CREDENTIALS]
    if account:
        out.append(str(Path(account).expanduser() / ".credentials.json"))
    return list(dict.fromkeys(out))


def _rules(paths: list[str]) -> list[str]:
    """Claude Code permission rules (`//abs` = an absolute path) for the Read and Edit tools."""
    out = []
    for p in paths:
        pat = f"/{p}" if Path(p).name in _FILE_NAMES else f"/{p}/**"
        out += [f"Read({pat})", f"Edit({pat})"]
    return out


def kit_checkout() -> tuple[Path, Path] | None:
    """(the git top of the kit's own package, its common .git dir), or None when the kit is not a git checkout."""
    pkg = Path(__file__).resolve().parent
    r = util.run(["git", "-C", str(pkg), "rev-parse", "--path-format=absolute", "--show-toplevel", "--git-common-dir"],
                 check=False)
    lines = [x.strip() for x in r.stdout.split("\n") if x.strip()] if r.returncode == 0 else []
    if len(lines) < 2:
        return None
    return Path(lines[0]).resolve(), Path(lines[1]).resolve()


def kit_write_paths(cfg: dict, role: str) -> tuple[list[str], list[str]]:
    """A role in guard.edit_kit_roles updates AgentryKit itself when the owner asks, so its shell may write
    the kit's checkout, its sibling worktrees (../agentrykit-*, the ones there now and the pattern), the repo's .git
    and the temp dir its tests use. Main's ref stays unwritable (only a file path can be denied: the packed-refs
    entry for main is left to the guard's hard block on moving main outside `ak merge`)."""
    roles = (cfg.get("guard") or {}).get("edit_kit_roles", ["assistant", "lead"])
    kit = kit_checkout() if role and role != "main" and role in (roles or []) else None
    if not kit:
        return [], []
    top, common = kit
    sibs = sorted(str(p) for p in top.parent.glob(f"{top.name}-*") if p.is_dir())
    write = [str(top), str(common), *sibs, str(top.parent / f"{top.name}-*"), tempfile.gettempdir()]
    return list(dict.fromkeys(write)), [str(common / "refs" / "heads" / "main")]


def settings(cfg: dict, state: Path, cwd: Path, root: Path | None = None, account: str = "",
             role: str = "") -> dict | None:
    """The `--settings` keys for a chat in `cwd`, or None when the sandbox is off for this project."""
    if not on(cfg):
        return None
    git_allow, git_deny = git_write_paths(cwd, root or cwd)
    kit_allow, kit_deny = kit_write_paths(cfg, role)
    git_allow, git_deny = git_allow + kit_allow, git_deny + kit_deny
    write = [str(cwd), str(state)] + git_allow
    deny = deny_paths(account)
    box: dict = {"enabled": True, "failIfUnavailable": True, "autoAllowBashIfSandboxed": True,
                 "allowUnsandboxedCommands": False,
                 "filesystem": {"allowWrite": list(dict.fromkeys(write)), "denyRead": deny}}
    if git_deny:
        box["filesystem"]["denyWrite"] = git_deny
    domains = [str(d) for d in (cfg.get("launch", {}).get("sandbox_domains") or []) if str(d).strip()]
    if domains:
        box["network"] = {"allowedDomains": domains}
    return {"sandbox": box, "permissions": {"deny": _rules(deny)}}
