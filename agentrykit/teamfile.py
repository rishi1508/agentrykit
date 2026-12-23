"""AGENTRYKIT.md: the team's shared AgentryKit setup, one plain file in the repo.

`.agentrykit/` is local to each developer's laptop and never goes into git (`ak init` adds it to
`.git/info/exclude`). What a team shares lives in `AGENTRYKIT.md` at the repo root instead: the project,
the gate and other commands, the roles, the rules and the team's own conventions, written so a person
can read and edit it.

- `ak init` reads it when it is there, to prefill the config (its commands still need your approval,
  like any command someone else wrote: `ak trust`).
- `ak share` writes or updates it from your local config. The `## Conventions` section (and anything
  else you write outside the sections below) is kept as it is.

Only shared values go in: never your profile, Claude login, machine limits or anything personal.
"""
from __future__ import annotations

import difflib
import re
import sys
from pathlib import Path
from typing import Any

from . import config as C
from . import util

NAME = "AGENTRYKIT.md"
# the config keys a team shares (machine limits, the Claude login, owner name, user type stay personal)
SHARED_PREFIXES = ("commands.", "models.")
SHARED_KEYS = ("project.name", "project.main_branch", "project.stack", "lead.mode")
NEVER = ("commands.gate_verified",)
SECTIONS = ("Project", "Commands", "Roles", "Rules", "Conventions")
KEY_SECTIONS = {"Project": ("project.", "lead."), "Commands": ("commands.", "models.")}
INTRO = ("Shared AgentryKit setup for this repo. Each developer runs `ak init`, which reads this file; the kit's "
         "own folder (`.agentrykit/`) stays on each laptop and is never committed. Update it with `ak share`.")
CONVENTIONS_STARTER = "Write the team's own conventions here (branch names, review habits, who to ask)."
_KEY_LINE = re.compile(r"^\s*[-*]\s*([a-z_]+\.[a-z_.]+)\s*:\s*(.*?)\s*$")
_ROLE_LINE = re.compile(r"^\s*[-*]\s*([a-z][a-z0-9-]{0,31})\s*(?:\(\s*cap\s+(\d+)\s*\))?\s*$")


def path(root: str | Path) -> Path:
    return Path(root) / NAME


def _shared(key: str) -> bool:
    return key not in NEVER and (key in SHARED_KEYS or key.startswith(SHARED_PREFIXES)) and C.field_for(key) is not None


def _fmt(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (list, dict)):
        return _toml(v)
    return str(v)


def _toml(v: Any) -> str:
    if isinstance(v, list):
        return "[" + ", ".join(_toml(x) for x in v) + "]"
    if isinstance(v, dict):
        return "{ " + ", ".join(f"{k} = {_toml(x)}" for k, x in v.items()) + " }"
    if isinstance(v, str):
        return '"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return _fmt(v)


def _split_sections(text: str) -> tuple[str, dict[str, str], list[tuple[str, str]]]:
    """-> (text before the first ## heading, {known section: body}, [(other heading, body)] in order)."""
    head, known, other = [], {}, []
    cur, body = None, []
    for line in text.splitlines():
        m = re.match(r"^##\s+(.+?)\s*$", line)
        if m:
            if cur is not None:
                (known.__setitem__(cur, "\n".join(body).strip("\n")) if cur in SECTIONS
                 else other.append((cur, "\n".join(body).strip("\n"))))
            cur, body = m.group(1), []
        elif cur is None:
            head.append(line)
        else:
            body.append(line)
    if cur is not None:
        (known.__setitem__(cur, "\n".join(body).strip("\n")) if cur in SECTIONS
         else other.append((cur, "\n".join(body).strip("\n"))))
    return "\n".join(head), known, other


def parse(text: str) -> tuple[dict, str, list[str]]:
    """-> (config tree, rules text, warnings). Unknown or personal keys are skipped with a warning."""
    tree: dict = {}
    warnings: list[str] = []
    _, sec, _ = _split_sections(text)
    for name in ("Project", "Commands"):
        for line in (sec.get(name) or "").splitlines():
            m = _KEY_LINE.match(line)
            if not m:
                continue
            key, raw = m.group(1), m.group(2).strip()
            if raw.startswith("`") and raw.endswith("`") and len(raw) >= 2:
                raw = raw[1:-1]
            if not _shared(key):
                warnings.append(f"{NAME}: {key} is not a shared setting; skipped")
                continue
            try:
                C._set_in(tree, key, C.parse_value(key, raw))
            except C.ConfigError as e:
                warnings.append(f"{NAME}: {e}")
    roles: dict = {}
    for line in (sec.get("Roles") or "").splitlines():
        m = _ROLE_LINE.match(line)
        if m:
            roles[m.group(1)] = {"cap": int(m.group(2))} if m.group(2) else {}
    if roles:
        tree["roles"] = roles
    rules = (sec.get("Rules") or "").strip()
    return tree, (rules + "\n" if rules else ""), warnings


def load(root: str | Path) -> tuple[dict, str, list[str]]:
    """The shared setup of this repo, or ({}, '', []) when there is no AGENTRYKIT.md."""
    f = path(root)
    if not f.is_file():
        return {}, "", []
    try:
        return parse(f.read_text())
    except (OSError, UnicodeDecodeError) as e:
        return {}, "", [f"{NAME}: {e}"]


def differs(shared: dict, local: dict) -> list[str]:
    """Shared keys (and the role list) where AGENTRYKIT.md and this laptop's config disagree."""
    out = []
    for key in C.SCHEMA:
        if _shared(key):
            try:
                v = C._get_in(shared, key)
            except KeyError:
                continue
            if C._get_in(local, key, None) != v:
                out.append(key)
    if shared.get("roles") and list(shared["roles"]) != list(local.get("roles") or {}):
        out.append("roles")
    return out


def render(tree: dict, rules: str, old: str = "") -> str:
    """The file for this config. Conventions and any section of the old file the kit does not own are kept."""
    head, sec, other = _split_sections(old) if old else ("", {}, [])
    project = C._get_in(tree, "project.name", "") or "this project"
    head = head.strip() or f"# AgentryKit: {project}\n\n{INTRO}"
    lines = [head, ""]
    for name in ("Project", "Commands"):
        lines.append(f"## {name}")
        lines.append("")
        for key in C.SCHEMA:
            if not key.startswith(KEY_SECTIONS[name]) or not _shared(key):
                continue
            v = C._get_in(tree, key, None)
            default = C.SCHEMA[key].default
            if v is None or v == "" or v == [] or (v == default and key not in SHARED_KEYS):
                continue
            lines.append(f"- {key}: `{_fmt(v)}`")
        lines.append("")
    lines += ["## Roles", ""]
    for n, r in (tree.get("roles") or {}).items():
        cap = (r or {}).get("cap") if isinstance(r, dict) else None
        lines.append(f"- {n}" + (f" (cap {cap})" if cap is not None else ""))
    lines.append("")
    lines += ["## Rules", "", (rules.strip() or "(none)"), ""]
    lines += ["## Conventions", "", (sec.get("Conventions") or CONVENTIONS_STARTER).strip(), ""]
    for h, body in other:
        lines += [f"## {h}", "", body.strip(), ""]
    return "\n".join(lines).rstrip() + "\n"


def write(root: str | Path, tree: dict | None = None) -> tuple[Path, bool]:
    """Write AGENTRYKIT.md from the local config (and rules.md). -> (path, changed)."""
    root = Path(root)
    if tree is None:
        tree = C.parse_file(util.config_path(root))
    rf = util.kit_dir(root) / "rules.md"
    rules = rf.read_text() if rf.is_file() else ""
    f = path(root)
    old = f.read_text() if f.is_file() else ""
    new = render(tree, rules, old)
    if new == old:
        return f, False
    util.atomic_write(f, new)
    return f, True


# ---------- CLI and palette ----------

def share(root: Path) -> list[str]:
    if not util.config_path(root).is_file():
        return ["ak share: no .agentrykit/config.toml here; run `ak init` first"]
    old = path(root).read_text() if path(root).is_file() else ""
    f, changed = write(root)
    if not changed:
        return [f"{NAME} is up to date"]
    diff = [x.rstrip("\n") for x in difflib.unified_diff(old.splitlines(True), f.read_text().splitlines(True), n=0)
            if x[:1] in "+-" and not x.startswith(("+++", "---"))] if old else []
    if diff:
        return [f"Updated {f.name} from your config (review with `git diff {NAME}` before committing):"] \
            + [f"  {x}" for x in diff[:12]] + (["  ..."] if len(diff) > 12 else [])
    return [f"Wrote {f.name}: the team's shared setup (project, commands, roles, rules).",
            f"  commit it like any file: git add {NAME} && git commit -m \"Share AgentryKit setup\"",
            "  teammates run `ak init`, which reads it (they approve its commands once)"]


def cmd_share(a) -> int:
    top = util.git_toplevel(Path(a.dir).resolve() if a.dir else Path.cwd())
    if not top:
        print("ak share: not inside a git repository", file=sys.stderr)
        return 2
    try:
        from ._ccommon import repo_root
        root = repo_root(top)
    except Exception:   # noqa: BLE001
        root = Path(top)
    try:
        lines = share(root)
    except C.ConfigError as e:
        print(f"ak share: {e}", file=sys.stderr)
        return 2
    for line in lines:
        print(line)
    return 2 if lines[0].startswith("ak share:") else 0


def palette_run(ctx) -> str:
    if ctx.root is None:
        return "Share setup: open a project first"
    ctx.say("\n".join(share(Path(ctx.root))))
    return ""


def register(sub) -> None:
    p = sub.add_parser("share", help=f"write {NAME}: the setup your team shares (commit it; .agentrykit/ stays local)",
                       description=f"Writes or updates {NAME} at the repo root from your local .agentrykit/ config: "
                                   "project, commands, roles and rules. Teammates' `ak init` reads it. The Conventions "
                                   "section and your own sections are kept.")
    p.add_argument("--dir", help="project directory (default: here)")
    p.set_defaults(func=cmd_share)
