"""`ak uninstall [--purge]`: take AgentryKit out of a project. Owner: A.

Default: close the cockpit, stop the watcher (when those modules can), remove the guard hook from
.claude/settings.json, the generated .claude/agents/agentrykit-*.md in every worktree and our line in
info/exclude. Your config (.agentrykit/), the board and the state dir stay, so `ak init` brings it back.
`--purge` also deletes .agentrykit/, the state dir, every ticket worktree and its agentrykit/* branch,
the trust entries `launch.pretrust` added to Claude's .claude.json, the watcher's systemd unit file and this
project's row in the machine registry (projects.toml),
after listing them (asks unless --yes). Empty .claude/agents/, .claude/settings.json and .claude/ that
only we filled are removed in both modes.
The profile (~/.config/agentrykit/profile.toml) is never touched; `ak profile reset` removes it.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Callable

from . import config as C
from . import util

EXCLUDE_LINES = ("/.claude/agents/agentrykit-*.md", ".claude/agents/agentrykit-*.md")


def _worktrees(root: Path) -> list[Path]:
    r = util.run(["git", "-C", str(root), "worktree", "list", "--porcelain"])
    paths = [Path(line[9:]) for line in r.stdout.splitlines() if line.startswith("worktree ")] \
        if r.returncode == 0 else []
    return paths or [root]


def agent_files(root: Path) -> list[Path]:
    out = []
    for wt in _worktrees(root):
        d = wt / ".claude" / "agents"
        out += sorted(d.glob("agentrykit-*.md")) if d.is_dir() else []
    return out


def _exclude_file(root: Path) -> Path | None:
    r = util.run(["git", "-C", str(root), "rev-parse", "--git-common-dir"])
    if r.returncode != 0:
        return None
    common = Path(r.stdout.strip())
    return (common if common.is_absolute() else root / common) / "info" / "exclude"


def remove_exclude(root: Path) -> bool:
    f = _exclude_file(root)
    if not f or not f.is_file():
        return False
    lines = f.read_text().splitlines()
    keep = [x for x in lines if x.strip() not in EXCLUDE_LINES]
    if len(keep) == len(lines):
        return False
    f.write_text("\n".join(keep) + ("\n" if keep else ""))
    return True


def _ticket_worktrees(root: Path) -> list[tuple[Path, str]]:
    """(path, branch) of every worktree on an agentrykit/* branch."""
    from ._ccommon import BRANCH_PREFIX
    out, cur = [], {}
    r = util.run(["git", "-C", str(root), "worktree", "list", "--porcelain"])
    for line in (r.stdout.splitlines() if r.returncode == 0 else []) + [""]:
        if line.startswith("worktree "):
            cur = {"path": line[9:]}
        elif line.startswith("branch "):
            cur["branch"] = line[7:].removeprefix("refs/heads/")
        elif not line and cur:
            if cur.get("branch", "").startswith(BRANCH_PREFIX):
                out.append((Path(cur["path"]), cur["branch"]))
            cur = {}
    return out


def _ticket_branches(root: Path) -> list[str]:
    from ._ccommon import BRANCH_PREFIX
    r = util.run(["git", "-C", str(root), "for-each-ref", "--format=%(refname:short)", f"refs/heads/{BRANCH_PREFIX}"])
    return r.stdout.split() if r.returncode == 0 else []


def _wt_base(root: Path) -> Path | None:
    try:
        from . import worktree as Wk
        from ._ccommon import load_config
        return Wk.wt_base(root, load_config(root))
    except Exception:   # noqa: BLE001 - best effort
        return None


def _trust_entries(state: Path) -> list[tuple[str, str]]:
    f = state / "pretrusted.json"
    try:
        return [tuple(x) for x in json.loads(f.read_text())] if f.is_file() else []
    except (OSError, ValueError, TypeError):
        return []


def _unit_file(root: Path) -> Path | None:
    try:
        from . import watcher as Wt
    except ImportError:
        return None
    f = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd" / "user" / Wt.unit_name(root)
    return f if f.is_file() else None


def _tidy_claude_dirs(root: Path) -> list[str]:
    """Remove .claude/agents/, .claude/settings.json and .claude/ when uninstall left them empty."""
    done = []
    for wt in _worktrees(root):
        d = wt / ".claude"
        agents, settings = d / "agents", d / "settings.json"
        if agents.is_dir() and not any(agents.iterdir()):
            agents.rmdir()
            done.append(agents)
        try:
            if settings.is_file() and json.loads(settings.read_text() or "{}") == {}:
                settings.unlink()
                done.append(settings)
        except (OSError, ValueError):
            pass
        if d.is_dir() and not any(d.iterdir()):
            d.rmdir()
    return [f"removed empty {p.relative_to(root) if p.is_relative_to(root) else p}" for p in done]


def _dirty(p: Path) -> bool:
    r = util.run(["git", "-C", str(p), "status", "--porcelain"])
    return r.returncode == 0 and bool(r.stdout.strip())


def _merged(root: Path, br: str) -> bool:
    main = C.load(root).get("project.main_branch") if util.config_path(root).is_file() else "main"
    return util.run(["git", "-C", str(root), "merge-base", "--is-ancestor", br, main or "main"]).returncode == 0


def _safe_to_delete(p: Path, root: Path) -> str | None:
    """Why `p` must not be deleted, or None."""
    p = p.resolve()
    if p in (Path("/"), Path.home().resolve(), root.resolve()) or root.resolve().is_relative_to(p):
        return f"{p} contains the project or your home"
    return None


def _unstage(root: Path, paths: list[str]) -> list[str]:
    """Take our leftovers out of the git index: a path that is back to what HEAD has (or was never
    committed and is gone) but still staged, e.g. by an init whose commit did not happen."""
    done = []
    for rel in paths:
        git = ["git", "-C", str(root)]
        if util.run(git + ["rev-parse", "-q", "--verify", "HEAD"]).returncode != 0:
            break
        same_as_head = util.run(git + ["diff", "--quiet", "HEAD", "--", rel]).returncode == 0
        staged = util.run(git + ["diff", "--cached", "--quiet", "--", rel]).returncode == 1
        if same_as_head and staged and util.run(git + ["reset", "-q", "--", rel]).returncode == 0:
            done.append(f"unstaged {rel}")
    return done


def _stop_cockpit(root: Path) -> str | None:
    try:
        from . import launch as L
        cfg = C.load(root, required=True).tree()
        cfg.setdefault("project", {})["root"] = str(root)   # the session is keyed by folder (launch.session_name)
        if L.has_session(cfg):
            L.kill_session(L.session_name(cfg), check=False)
            return f"closed the cockpit ({L.session_name(cfg)})"
    except Exception:   # noqa: BLE001 - best effort
        return None
    return None


def _stop_watcher(root: Path) -> str | None:
    try:
        from . import watcher as Wt
    except ImportError:
        return None
    stop = getattr(Wt, "stop", None)
    if not stop:
        return None
    try:
        msg = stop(root)
        return None if not msg or "not running" in msg else msg
    except Exception as e:   # noqa: BLE001
        return f"watcher not stopped: {e}"


def run_uninstall(root: Path, *, purge: bool = False, yes: bool = False, out: Callable[[str], None] = print,
                  inp: Callable[[str], str] = input, interactive: bool | None = None,
                  stop_procs: bool = True, force: bool = False) -> int:
    from . import guard as G
    interactive = sys.stdin.isatty() if interactive is None else interactive
    kit = util.kit_dir(root)
    state = util.state_dir(root, create=False)
    from . import trust as T
    owned_trust = T._file(root)                      # the owner's approval of this repo's commands
    targets = [p for p in (kit, state, owned_trust) if p.exists()] if purge else []
    wts = _ticket_worktrees(root) if purge else []
    branches = _ticket_branches(root) if purge else []
    # unsaved work stays unless --force: a worktree with uncommitted files, a branch not merged into main
    dirty = set() if force else {p for p, _ in wts if _dirty(p)}
    held = {br for p, br in wts if p in dirty}
    unmerged = set() if force else {br for br in branches if br not in held and not _merged(root, br)}
    trust = _trust_entries(state) if purge and state.exists() else []
    unit = _unit_file(root) if purge else None
    from . import registry as R
    try:
        reg = purge and R.is_registered(root)
    except R.RegistryError:
        reg = False
    for p in targets:
        why = _safe_to_delete(p, root)
        if why:
            out(f"ak uninstall: refusing to delete {p}: {why}")
            return 2
    if (targets or wts or branches or trust or unit or reg) and not yes:
        out("--purge deletes:")
        for p in targets:
            out(f"  {p}{'/' if p.is_dir() else ''}  ({sum(1 for _ in p.rglob('*')) if p.is_dir() else 1} files)")
        for p, br in wts:
            flag = "" if not _dirty(p) else ("  HAS UNCOMMITTED CHANGES" + ("" if force else ": kept unless --force"))
            out(f"  worktree {p} ({br}){flag}")
        for br in branches:
            flag = "" if _merged(root, br) else ("  NOT MERGED" + ("" if force else ": kept unless --force"))
            out(f"  branch {br}{flag}")
        for f, key in trust:
            out(f"  the trust entry for {key} in {f}")
        if unit:
            out(f"  {unit}")
        if reg:
            out(f"  this project's row in {R.path()}")
        if not interactive:
            out("ak uninstall: add --yes to delete them")
            return 1
        if inp("Delete them? [y/N] ").strip().lower() not in ("y", "yes"):
            out("nothing deleted")
            return 1
    done = []
    if stop_procs:
        done += [m for m in (_stop_cockpit(root), _stop_watcher(root)) if m]
    if G.uninstall(root):
        done.append("removed the guard hook from .claude/settings.json")
    files = agent_files(root)
    for f in files:
        f.unlink()
    if files:
        done.append(f"removed {len(files)} generated agent file(s)")
    if remove_exclude(root):
        done.append("removed our line from info/exclude")
    for p, br in wts:
        if p in dirty:
            done.append(f"kept worktree {p} ({br}): it has uncommitted files (--force deletes it)")
            continue
        r = util.run(["git", "-C", str(root), "worktree", "remove", "--force", str(p)])
        done.append(f"removed worktree {p}" if r.returncode == 0 else f"worktree {p} not removed: {r.stderr.strip()}")
    for br in branches:
        if br in held:
            continue
        if br in unmerged:
            done.append(f"kept branch {br}: it is not merged (--force deletes it)")
            continue
        r = util.run(["git", "-C", str(root), "branch", "-D", br])
        done.append(f"deleted branch {br}" if r.returncode == 0 else f"branch {br} not deleted: {r.stderr.strip()}")
    base = _wt_base(root) if wts else None
    if base and base.is_dir() and not any(base.iterdir()):
        base.rmdir()
    if trust:
        from . import launch as L
        for f, key in trust:
            if L.untrust(Path(f), key):
                done.append(f"removed the trust entry for {key} from {f}")
    if unit:
        unit.unlink()
        done.append(f"deleted {unit} (run: systemctl --user daemon-reload)")
    done += _tidy_claude_dirs(root)
    for p in targets:
        shutil.rmtree(p) if p.is_dir() else p.unlink()
        done.append(f"deleted {p}")
    if purge:
        from . import plugins as P
        dropped = P.forget_project(util.project_id(root))
        if dropped:
            done.append(f"dropped this project from plugin(s): {', '.join(dropped)} (their code and config stay)")
        if reg and R.forget(root):
            done.append(f"removed this project from the machine registry ({R.path()})")
        R.remove_if_empty()
        for d in (owned_trust.parent, owned_trust.parent.parent):        # _owner/trust/, then _owner/, if empty
            if d.is_dir() and not any(d.iterdir()):
                d.rmdir()
        if state.parent.name == util.APP and state.parent.is_dir() and not any(state.parent.iterdir()):
            state.parent.rmdir()
    done += _unstage(root, [util.KIT_DIR, ".claude"])
    for line in done or ["nothing to remove"]:
        out(line)
    if purge and kit in targets:
        tracked = util.run(["git", "-C", str(root), "ls-files", "--", ".agentrykit"]).stdout.strip()
        if tracked:
            out("commit the removal: git add -A .agentrykit .claude && git commit -m 'Remove AgentryKit'")
    elif not purge:
        out("kept .agentrykit/ and the board; `ak uninstall --purge` deletes them, `ak init` restores the rest")
    if purge:
        from . import profile as Pf
        if Pf.path().is_file():
            out(f"your own preferences stay in {Pf.path()} (`ak profile reset` removes them)")
    return 0


def cmd_uninstall(a) -> int:
    root = Path(a.dir).resolve() if a.dir else (util.find_project_root() or Path.cwd())
    if not util.git_toplevel(root):
        print(f"ak uninstall: {root} is not a git repository", file=sys.stderr)
        return 2
    return run_uninstall(root, purge=a.purge, yes=a.yes, force=a.force)


def register(sub) -> None:
    p = sub.add_parser("uninstall", help="remove the guard, generated agents and our git exclude (--purge: config + state too)")
    p.add_argument("--purge", action="store_true", help="also delete .agentrykit/ and the state dir (lists them first)")
    p.add_argument("--yes", "-y", action="store_true", help="do not ask before --purge deletes")
    p.add_argument("--force", action="store_true",
                   help="with --purge: also delete worktrees with uncommitted files and branches that are not merged")
    p.add_argument("--dir", help="project directory (default: here)")
    p.set_defaults(func=cmd_uninstall)
