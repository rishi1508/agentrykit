"""`ak self-update`: bring this AgentryKit checkout up to date with its own upstream.

    ak self-update            # fetch the checkout's upstream, fast-forward, then check the project's config
    ak self-update --check    # say whether an update is waiting; change nothing

It runs only when you run it (never in the background), talks only to the remote the checkout already
tracks (`git rev-parse @{u}`), and only fast-forwards: local edits or local commits in the kit stop it
with a plain message. After an update, the new code checks the project's config format and says
whether `ak config migrate` is needed.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import agentrykit
from agentrykit import util


class UpdateError(Exception):
    pass


def kit_dir() -> Path:
    """The checkout this `ak` runs from (AGENTRYKIT_KIT_DIR overrides it, for tests)."""
    env = os.environ.get("AGENTRYKIT_KIT_DIR")
    return Path(env).resolve() if env else Path(agentrykit.__file__).resolve().parent.parent


def _git(kit: Path, *args: str, timeout: float = 120) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(kit), *args], capture_output=True, text=True, timeout=timeout)


def _out(kit: Path, *args: str) -> str:
    r = _git(kit, *args)
    return r.stdout.strip() if r.returncode == 0 else ""


def file_version(kit: Path) -> str:
    """__version__ as written in the checkout's files (the running process may be older)."""
    try:
        m = re.search(r'__version__\s*=\s*"([^"]+)"', (kit / "agentrykit" / "__init__.py").read_text())
    except OSError:
        return "?"
    return m.group(1) if m else "?"


# a wheel install (pipx) is not a clone: README "Install" says how it updates
PACKAGE_UPDATE = "build the new version's wheel and run `pipx install --force` on it (README, Install)"


def _own_checkout(kit: Path) -> bool:
    """`kit` is the top of an AgentryKit clone, not a folder (site-packages of a pipx venv, say) that happens
    to sit inside some other git repo: self-update must never move that repo."""
    top = _out(kit, "rev-parse", "--show-toplevel")
    try:
        return bool(top) and Path(top).resolve() == kit.resolve() and (kit / "agentrykit" / "__init__.py").is_file()
    except OSError:
        return False


def describe(kit: Path | None = None) -> str:
    """One line for `ak doctor`: version, commit, and where it updates from."""
    kit = kit or kit_dir()
    v = agentrykit.__version__
    sha = _out(kit, "rev-parse", "--short", "HEAD") if _own_checkout(kit) else ""
    if not sha:
        return f"{v} (installed as a package, not a git checkout: to update, {PACKAGE_UPDATE})"
    up = _out(kit, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    return f"{v} ({sha}{', updates from ' + up if up else ', no upstream set'})"


def _state(kit: Path) -> tuple[str, str]:
    """(upstream ref, remote name). Raises UpdateError when the checkout cannot self-update."""
    if not _own_checkout(kit):
        raise UpdateError(f"{kit} is not a git checkout (a package install); to update, {PACKAGE_UPDATE}")
    up = _out(kit, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    if not up:
        br = _out(kit, "branch", "--show-current") or "HEAD"
        raise UpdateError(f"the kit's branch {br!r} tracks no upstream; set one with "
                          f"`git -C {kit} branch --set-upstream-to <remote>/<branch>`")
    remote = _out(kit, "config", f"branch.{_out(kit, 'branch', '--show-current')}.remote") or up.split("/")[0]
    dirty = _out(kit, "status", "--porcelain", "--untracked-files=no")
    if dirty:
        raise UpdateError(f"the kit checkout has local edits ({len(dirty.splitlines())} file(s)); "
                          f"commit or discard them in {kit} first")
    return up, remote


def check(kit: Path | None = None, fetch: bool = True) -> dict:
    """{upstream, behind, ahead, current, latest}. Fetches only from the checkout's own remote."""
    kit = kit or kit_dir()
    up, remote = _state(kit)
    if fetch:
        r = _git(kit, "fetch", "--quiet", remote, timeout=300)
        if r.returncode != 0:
            raise UpdateError(f"git fetch {remote} failed: {(r.stderr or r.stdout).strip()[:300]}")
    counts = _out(kit, "rev-list", "--left-right", "--count", f"HEAD...{up}").split()
    ahead, behind = (int(counts[0]), int(counts[1])) if len(counts) == 2 else (0, 0)
    return {"upstream": up, "ahead": ahead, "behind": behind,
            "current": _out(kit, "rev-parse", "--short", "HEAD"), "latest": _out(kit, "rev-parse", "--short", up)}


def update(kit: Path | None = None) -> dict:
    """Fast-forward the checkout to its upstream. Returns check() plus old/new version and `updated`."""
    kit = kit or kit_dir()
    st = check(kit)
    st.update(old_version=file_version(kit), new_version=file_version(kit), updated=False)
    if st["ahead"]:
        raise UpdateError(f"the kit has {st['ahead']} local commit(s) not on {st['upstream']}; "
                          "self-update only fast-forwards (merge or reset it yourself)")
    if not st["behind"]:
        return st
    r = _git(kit, "merge", "--ff-only", "--quiet", st["upstream"])
    if r.returncode != 0:
        raise UpdateError(f"fast-forward failed: {(r.stderr or r.stdout).strip()[:300]}")
    st.update(new_version=file_version(kit), updated=True, current=_out(kit, "rev-parse", "--short", "HEAD"))
    return st


def _post_update_config(kit: Path) -> None:
    """Run the NEW code's `ak config migrate --dry-run` for this project, if there is one."""
    root = util.find_project_root()
    if root is None or not util.config_path(root).is_file():
        return
    env = dict(os.environ, PYTHONPATH=str(kit) + (os.pathsep + os.environ["PYTHONPATH"]
                                                  if os.environ.get("PYTHONPATH") else ""))
    r = subprocess.run([sys.executable, "-m", "agentrykit", "config", "migrate", "--dry-run"], cwd=root,
                       env=env, capture_output=True, text=True, timeout=60)
    out = (r.stdout + r.stderr).strip()
    if out:
        print(out)


VIEW_PANES = ("agentrykit board list --watch", "agentrykit home panel")


def respawn_views(rows: str | None = None) -> int:
    """Restart the kit's own view panes (the live board, Home's panels) in every kit session, so they run the
    code just installed instead of the old one for days. Chat panes are never touched. Returns how many."""
    from agentrykit import launch as L
    if rows is None:
        try:
            rows = L.tmux("list-panes", "-a", "-F", L.SEP.join(["#{pane_id}", "#{session_name}", "#{pane_start_command}"]),
                          check=False)
        except L.LaunchError:
            return 0
    n = 0
    for line in rows.splitlines():
        pane, sess, cmd = (line.split(L.SEP) + ["", ""])[:3]
        if pane and sess.startswith("agentrykit-") and any(v in cmd for v in VIEW_PANES):
            L.tmux("respawn-pane", "-k", "-t", pane, check=False)
            n += 1
    return n


def cmd_self_update(a) -> int:
    kit = kit_dir()
    try:
        if a.check:
            st = check(kit)
            if st["ahead"]:
                print(f"kit has {st['ahead']} local commit(s) not on {st['upstream']}; self-update would refuse")
                return 1
            if st["behind"]:
                print(f"update waiting: {st['behind']} new commit(s) on {st['upstream']} "
                      f"({st['current']} -> {st['latest']}); run `ak self-update`")
            else:
                print(f"up to date ({agentrykit.__version__}, {st['current']})")
            return 0
        st = update(kit)
    except (UpdateError, subprocess.TimeoutExpired) as e:
        print(f"ak self-update: {e}", file=sys.stderr)
        return 1
    if not st["updated"]:
        print(f"already up to date ({st['old_version']}, {st['current']})")
        return 0
    print(f"updated {st['old_version']} -> {st['new_version']} ({st['behind']} commit(s), now {st['current']})")
    _post_update_config(kit)
    n = respawn_views()
    if n:
        print(f"restarted {n} board/panel pane(s) on the new code")
    print("running watchers restart on the new code at their next quiet tick (open chats keep running)")
    return 0


def register(sub) -> None:
    p = sub.add_parser("self-update", help="update AgentryKit from its own git upstream (fast-forward only)")
    p.add_argument("--check", action="store_true", help="say whether an update is waiting; change nothing")
    p.set_defaults(func=cmd_self_update)
