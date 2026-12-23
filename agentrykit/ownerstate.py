"""What only the owner may decide, kept where no chat can write it.

Both files live in <state>/agentrykit/_owner/ (web.owner_dir), which the guard keeps every chat out of:

- approvals/<project-id>.json  the owner's own copy of `[approvals]`, written only by `ak config set|unset
  approvals.*` run outside a chat. The guard and `ak merge` read it: a key counts as off (false) only when
  both this copy and the repo's config say so. A commit, a sed or a symlink into .agentrykit/ can make the
  repo file stricter, never looser.
- main/<project-id>.sha        "<sha> <branch>": where the gate last left the trunk (project.main_branch). `ak merge` refuses when main is somewhere
  else (a commit made on main by hand) until the owner looks and runs `ak merge --accept-main`.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from . import util

APPROVAL_KEYS = ("push", "tag", "deploy", "money", "messages", "settings", "release", "delete_data")
# Paths a merge may change only with the owner: the kit config and committed Claude settings.
PROTECTED_DIFF_HELP = ".agentrykit/config.toml, .claude/settings*.json"


def owner_dir() -> Path:
    return util.xdg_state_home() / util.APP / "_owner"


def _pid(root: str | os.PathLike) -> str:
    return util.project_id(util.git_common_root(root) or root)


def _write(f: Path, text: str) -> None:
    f.parent.mkdir(parents=True, exist_ok=True)
    for d in (owner_dir(), f.parent):
        os.chmod(d, 0o700)
    util.atomic_write(f, text, mode=0o600)


# ---------- approvals

def approvals_file(root: str | os.PathLike) -> Path:
    return owner_dir() / "approvals" / f"{_pid(root)}.json"


def owner_approvals(root: str | os.PathLike) -> dict | None:
    """The owner's copy, or None when the owner never set one on this machine."""
    try:
        data = json.loads(approvals_file(root).read_text())
    except (OSError, ValueError):
        return None
    return {k: bool(v) for k, v in data.items()} if isinstance(data, dict) else None


def set_owner_approval(root: str | os.PathLike, key: str, value: bool | None) -> None:
    """Record one key (None = back to the default, true). The caller checked that a human runs it."""
    cur = owner_approvals(root) or {}
    if value is None:
        cur.pop(key, None)
    else:
        cur[key] = bool(value)
    _write(approvals_file(root), json.dumps(cur, indent=1, sort_keys=True) + "\n")


def effective_approvals(root: str | os.PathLike, repo: dict | None) -> dict:
    """true = needs the owner. Off only when the repo file AND the owner's copy both say false."""
    owner = owner_approvals(root) or {}
    repo = repo or {}
    keys = set(APPROVAL_KEYS) | set(repo) | set(owner)
    return {k: bool(repo.get(k, True)) or bool(owner.get(k, True)) for k in keys}


def unconfirmed(root: str | os.PathLike, repo: dict | None) -> list[str]:
    """Keys the repo file turns off that the owner has not turned off: the guard still asks for them."""
    owner = owner_approvals(root) or {}
    return sorted(k for k, v in (repo or {}).items() if v is False and owner.get(k, True))


# ---------- main's last gated sha

def main_file(root: str | os.PathLike) -> Path:
    return owner_dir() / "main" / f"{_pid(root)}.sha"


def _main_record(root: str | os.PathLike) -> tuple[str | None, str | None]:
    """(sha, branch) from "<sha> <branch>"; an older record holds the sha alone (branch None)."""
    try:
        words = main_file(root).read_text().split()
    except OSError:
        return None, None
    return (words[0] if words else None), (words[1] if len(words) > 1 else None)


def recorded_main(root: str | os.PathLike) -> str | None:
    return _main_record(root)[0]


def recorded_branch(root: str | os.PathLike) -> str | None:
    """The branch the recorded sha was taken from (None: an old sha-only record, taken as the trunk)."""
    return _main_record(root)[1]


def record_main(root: str | os.PathLike, sha: str, branch: str | None = None) -> None:
    _write(main_file(root), f"{sha} {branch or trunk(root)}\n")


def trunk(root: str | os.PathLike) -> str:
    """The project's trunk (project.main_branch), read from the main checkout's config, never a worktree's: a
    ticket worktree has no .agentrykit/ of its own, and its "main" is a stale local branch. A config that
    does not parse keeps the recorded branch."""
    from . import config as C
    try:
        return str(C.load(util.git_common_root(root) or Path(root)).get("project.main_branch") or "main")
    except Exception:  # noqa: BLE001 - a broken config must not switch the trunk to "main"
        return recorded_branch(root) or "main"


# ---------- what the gate tested, and what was accepted for the owner

GATED_KEEP = 5000      # patch-ids kept per project (newest last)


def gated_file(root: str | os.PathLike) -> Path:
    return owner_dir() / "gated" / f"{_pid(root)}.txt"


def gated(root: str | os.PathLike) -> set[str]:
    """Patch-ids of the commits the gate landed: a local user's commit seen again later (rebased, or back from
    the remote) counts as gate-tested only when its patch-id is here."""
    try:
        return {x for x in gated_file(root).read_text().split() if x}
    except OSError:
        return set()


def record_gated(root: str | os.PathLike, patch_ids: list[str]) -> None:
    new = [p for p in patch_ids if p]
    if not new:
        return
    try:
        old = gated_file(root).read_text().split()
    except OSError:
        old = []
    keep = [p for p in old if p not in set(new)] + new
    _write(gated_file(root), "\n".join(keep[-GATED_KEEP:]) + "\n")


def accepted_file(root: str | os.PathLike) -> Path:
    return owner_dir() / "accepted" / f"{_pid(root)}.jsonl"


def accepted(root: str | os.PathLike) -> list[dict]:
    """Main moves accepted without the owner (a remote sync, a top chat in 47 mode), not yet seen by the owner:
    the task pane shows them under "Accepted for you" until the owner runs `ak merge --accept-main` themselves."""
    out = []
    try:
        for line in accepted_file(root).read_text().splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if isinstance(e, dict):
                out.append(e)
    except OSError:
        pass
    return out


def add_accepted(root: str | os.PathLike, entry: dict) -> None:
    rows = accepted(root)[-49:] + [entry]
    _write(accepted_file(root), "".join(json.dumps(e, sort_keys=True) + "\n" for e in rows))


def clear_accepted(root: str | os.PathLike) -> None:
    try:
        accepted_file(root).unlink()
    except OSError:
        pass


# ---------- protected paths in a diff

# Files that steer every later chat: the kit's config, rules, roles and learned notes, Claude's settings,
# commands, agents and hooks, project instructions, MCP servers, the team's shared setup. At any depth.
PROTECTED = ("**/.agentrykit/**", "**/.claude/**", "**/CLAUDE.md", "**/.mcp.json", "**/AGENTRYKIT.md")
# What a gate command's first word makes it read, beyond the scripts it names.
_NPM = ("**/package.json", "**/package-lock.json", "**/npm-shrinkwrap.json", "**/yarn.lock", "**/pnpm-lock.yaml",
        "**/pnpm-workspace.yaml", "**/bun.lockb", "**/bun.lock", "**/.npmrc", "**/.yarnrc.yml", "scripts/**")
_PY = ("pyproject.toml", "setup.cfg", "setup.py", "pytest.ini", "tox.ini", "noxfile.py", "**/conftest.py",
       "uv.lock", "poetry.lock")
_MAKE = ("Makefile", "GNUmakefile", "makefile", "**/*.mk")
TOOL_INPUTS = {
    **dict.fromkeys(("npm", "npx", "yarn", "pnpm", "pnpx", "bun", "bunx", "node", "corepack"), _NPM),
    **dict.fromkeys(("python", "python3", "pytest", "tox", "nox", "uv", "poetry", "hatch"), _PY),
    **dict.fromkeys(("make", "gmake"), _MAKE),
    "cargo": ("**/Cargo.toml", "Cargo.lock", "**/build.rs", ".cargo/**"),
    "go": ("go.mod", "go.sum"),
}
SHELLS = ("sh", "bash", "dash", "zsh", "ksh", "source", ".")
PROTECTED_DIFF_HELP = ".agentrykit/**, .claude/**, CLAUDE.md, .mcp.json and the gate's inputs (commands.gate_inputs)"


def _words(cmd: str) -> list[list[str]]:
    """The simple commands of a shell line, split at `&&`, `||`, `;`, `|`, `(`, `)`."""
    import shlex
    lex = shlex.shlex(cmd, posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    try:
        toks = list(lex)
    except ValueError:              # an unclosed quote: the words before it still count
        toks = cmd.replace("'", " ").replace('"', " ").split()
    out, cur = [], []
    for w in toks:
        if w and all(c in "&|;()" for c in w):
            out.append(cur)
            cur = []
        else:
            cur.append(w)
    return [c for c in out + [cur] if c]


def _script(p: str) -> list[str]:
    """A script the gate runs, and its folder when it has one (scripts there may source each other)."""
    p = p.removeprefix("./")
    if not p or p.startswith(("/", "-", "$", "~")) or ".." in p.split("/"):
        return []
    d = p.rpartition("/")[0]
    return [p] + ([f"{d}/**"] if d else [])


def _derive(cmd: str) -> list[str]:
    out: list[str] = []
    for c in _words(cmd or ""):
        while c and "=" in c[0] and not c[0].startswith("="):    # FOO=1 sh x
            c = c[1:]
        if c and c[0] in ("env", "exec", "time", "nice", "command"):
            c = c[1:]
        if not c:
            continue
        tool = c[0].rpartition("/")[2]
        out += TOOL_INPUTS.get(tool, ())
        if c[0].startswith("./") or ("/" in c[0] and not c[0].startswith("/")):
            out += _script(c[0])
        elif tool in SHELLS or tool in TOOL_INPUTS:
            args = [a for a in c[1:] if not a.startswith("-")]
            if args and (tool in SHELLS or args[0].endswith((".sh", ".py", ".js", ".mjs", ".cjs", ".ts"))):
                out += _script(args[0])
    return out


def gate_inputs(cfg: dict | None) -> list[str]:
    """Patterns of the files main's gate runs: derived from `commands.gate`, `commands.gate_slim` and
    `commands.worktree_setup` (which runs first in the gate's checkout), plus whatever the owner lists in `commands.gate_inputs`. Read from
    main's config, which is itself protected, so a branch cannot shrink it."""
    c = (cfg or {}).get("commands") or {}
    out = _derive(str(c.get("gate") or "")) + _derive(str(c.get("gate_slim") or "")) \
        + _derive(str(c.get("gate_bisect") or "")) \
        + _derive(str(c.get("worktree_setup") or ""))
    extra = c.get("gate_inputs") or []
    out += [str(x) for x in (extra if isinstance(extra, list) else [extra]) if str(x).strip()]
    return list(dict.fromkeys(out))


def _match(parts: list[str], pat: list[str]) -> bool:
    import fnmatch
    if not pat:
        return not parts
    if pat[0] == "**":
        return any(_match(parts[i:], pat[1:]) for i in range(len(parts) + 1))
    return bool(parts) and fnmatch.fnmatchcase(parts[0], pat[0]) and _match(parts[1:], pat[1:])


def matches(path: str, pattern: str) -> bool:
    """`**` is any number of folders, `*` and `?` stay inside one name; case matters."""
    return _match(path.split("/"), pattern.strip("/").split("/"))


def protected_paths(files: list[str], cfg: dict | None = None) -> list[str]:
    """The files of a diff that only the owner lands: PROTECTED, and the gate's inputs when `cfg` (main's
    config) is given."""
    pats = list(PROTECTED) + gate_inputs(cfg)
    return [f for f in files if any(matches(f, p) for p in pats)]


# ---------- 47 mode (launch.mode47; read by guard.mode47_on)

def set_mode47(root: str | os.PathLike | None, value: bool | None) -> None:
    """The owner's 47-mode switch for one project (root None = every project). None = back to unset.
    The caller checked that the owner runs it (owner.refusal)."""
    from . import guard
    key = guard.project_id(util.git_common_root(root) or Path(root)) if root else guard.MODE47_DEFAULT
    cur = guard.mode47_owner()
    if value is None:
        cur.pop(key, None)
    else:
        cur[key] = bool(value)
    _write(Path(guard.mode47_file()), json.dumps(cur, indent=1, sort_keys=True) + "\n")


def new_mode47_run() -> str:
    """`ak --47`: a run token. Chats started with it in AGENTRYKIT_47 are in 47 mode; no chat can mint one."""
    import secrets
    tok = secrets.token_hex(16)
    _write(owner_dir() / "mode47-runs" / tok, "")
    return tok
