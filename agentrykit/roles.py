"""Role packs: generic role briefs shipped with the kit, tuned in layers and rendered at launch.

`ak roles list | enable | disable | new | add | show [--layers] | edit | reset | diff | set` (docs/ROLES.md)

Layers, lowest to highest: the shipped template < user overrides (~/.config/agentrykit/roles/<name>.md,
every project) < project overrides (.agentrykit/roles/<name>.md) < the ticket's `prefs:` notes. An
override file is a full replacement (its text before `## My preferences`) and/or an append-only
`## My preferences` block; the highest body wins and every preferences block is kept, in layer order.
`_all.md` in a layer holds preferences for every role. The safety block is appended after all of it and
no override can remove it. Files keep their `{{placeholders}}`; `render()` fills them from the config.
A full override records the shipped template it started from (`<!-- ak:base <role> <hash> -->`) so
`ak doctor` can say when the shipped brief changed under it; overrides are never overwritten.
"""
from __future__ import annotations

import argparse
import difflib
import hashlib
import os
import re
import shlex
import subprocess
import sys
import tomllib
from pathlib import Path

from . import term

PACK_DIR = Path(__file__).resolve().parent / "roles"
STATE_DIR = ".agentrykit"
MAX_ROLE_BYTES = 2688  # per rendered role brief (CRITIQUE: lean worker start); +640 for the Ardia browser rule
MAX_LEAD_BYTES = 5440  # the long-lived top chats (lead, assistant) carry the token plan and how to reach Home; read once, resumed; +512 for the Ardia browser rule; +576 for numbered answers and the NEEDS line

CORE = ["lead", "developer", "reviewer"]
OPTIONAL = ["assistant", "ops", "qa", "analyst", "support", "growth", "compliance", "explainer", "evangelist"]

# kind: solo = one long-lived chat, team = a fresh chat per ticket. Used by init for config defaults.
DEFAULTS: dict[str, dict] = {
    "lead": {"kind": "solo", "cap": 1, "summary": "runs the team under the assistant (team setups)"},
    "developer": {"kind": "team", "cap": 2, "summary": "builds one ticket per chat, merges via the gate"},
    "reviewer": {"kind": "team", "cap": 1, "summary": "reviews a change against its ticket"},
    "assistant": {"kind": "solo", "cap": 1, "summary": "the chat the owner talks to; runs the team if no lead"},
    "ops": {"kind": "team", "cap": 1, "summary": "CI, releases, deploys, monitoring"},
    "qa": {"kind": "team", "cap": 1, "summary": "tests a change or release candidate like a user"},
    "analyst": {"kind": "team", "cap": 1, "summary": "answers data questions, read-only"},
    "support": {"kind": "team", "cap": 1, "summary": "triages user messages, drafts replies"},
    "growth": {"kind": "team", "cap": 1, "summary": "outreach and listing drafts"},
    "compliance": {"kind": "team", "cap": 1, "summary": "policy and privacy checks"},
    "explainer": {"kind": "team", "cap": 1, "summary": "explains how the system works"},
    "evangelist": {"kind": "team", "cap": 1, "summary": "blunt second opinion on business and tech"},
}

DEFAULT_APPROVALS = ["push", "tag", "deploy", "money", "messages", "settings"]
_NAME = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
_PLACEHOLDER = re.compile(r"\{\{(\w+)\}\}")
_SECTION = re.compile(r"\{\{([#^])(\w+)\}\}(.*?)\{\{/\2\}\}", re.S)   # {{#solo}}..{{/solo}}, {{^solo}}..
PREFS_HEADING = "## My preferences"
_PREFS = re.compile(r"^## my preferences\s*$", re.I | re.M)
_BASE = re.compile(r"^<!-- ak:base ([a-z][a-z0-9-]*) ([0-9a-f]{12}) -->\s*$", re.M)
VIEW_START, VIEW_END = "<!-- ak:view (read-only: anything up to ak:/view is dropped on save)", "ak:/view -->"
_VIEW = re.compile(r"<!-- ak:view .*?ak:/view -->\n*", re.S)
LAYERS = ("user", "project")
ALL = "_all"   # a layer's preferences for every role


# ---- the top chat ----

def top_role(cfg) -> str:
    """The chat the owner talks to: "assistant" when that role is enabled (always, for a solo setup after
    migration), else "lead". `cfg` is a config dict (raw or merged) or a config.Config."""
    data = getattr(cfg, "data", cfg) or {}
    roles = data.get("roles") or {}
    solo = (data.get("project") or {}).get("user_type", "solo") == "solo"
    if "assistant" in roles:
        return "assistant"
    if "lead" in roles:
        return "assistant" if solo else "lead"   # a solo [roles.lead] not yet migrated is the assistant
    return "assistant" if solo else "lead"


def is_solo(cfg) -> bool:
    """One top chat that also runs the team: solo, or any setup without a separate lead."""
    data = getattr(cfg, "data", cfg) or {}
    return top_role(data) == "assistant" and "lead" not in (data.get("roles") or {})


def top_chat_name(cfg, fallback: str = "this project") -> str:
    data = getattr(cfg, "data", cfg) or {}
    proj = (data.get("project") or {}).get("name") or fallback
    return f"{proj}'s Assistant" if top_role(data) == "assistant" else f"{proj} Lead"


MIGRATED_NOTE = "migrated: the lead is now {project}'s Assistant (same duties)"


def _note_path(root: Path) -> Path:
    from . import util
    return util.state_dir(root) / "migrated-top-role.txt"


def migrate_top_role(root: Path) -> list[str]:
    """Persist the solo lead -> assistant move (config.toml, the project brief override, open tickets).
    Safe to run any time: each step only acts on what is still left over. Returns what it did."""
    from . import config as C
    from . import util
    did: list[str] = []
    path = root / STATE_DIR / "config.toml"
    if path.is_file():
        with util.file_lock(util.kit_dir(root) / ".config.lock", timeout=10):
            raw = tomllib.loads(path.read_text())
            new = C._migrate_top_role(raw)   # load_config() already shows this view; this writes it
            if new is not raw:
                C.save(root, new)
                did.append("config: [roles.lead] -> [roles.assistant]")
    cfg = load_config(root)
    roles_ = cfg.get("roles") or {}
    if top_role(cfg) != "assistant" or "lead" in roles_:
        return did
    old = project_role_path(root, "lead")
    if old.is_file():
        dest = project_role_path(root, "assistant")
        body, prefs, _ = split_override(old.read_text())
        if not dest.exists():
            dest.write_text(old.read_text())
        elif prefs:
            with dest.open("a") as fh:
                fh.write(("" if _PREFS.search(dest.read_text()) else f"\n{PREFS_HEADING}\n") + prefs + "\n")
        old.rename(old.with_name("lead.md.migrated"))
        did.append(f"brief: .agentrykit/roles/lead.md -> {_short(dest)}")
    n = retarget_tickets(root, "lead", "assistant")
    if n:
        did.append(f"tickets: {n} open lead ticket(s) -> assistant")
    if did:
        note = MIGRATED_NOTE.format(project=(cfg.get("project") or {}).get("name") or root.name)
        try:
            np_ = _note_path(root)
            np_.parent.mkdir(parents=True, exist_ok=True)
            if not np_.exists():
                np_.write_text(note + "\n")
        except OSError:
            pass
    return did


def retarget_tickets(root: Path, old: str, new: str) -> int:
    """Re-role open tickets (status new/triaged/in-progress/blocked/review) from `old` to `new`."""
    from . import board as B
    try:
        bd = B.board_for(root)
        ts = bd.all()
    except Exception:  # noqa: BLE001 - no board yet means no tickets
        return 0
    n = 0
    for t in ts:
        if t.get("role") == old and t.get("status") in OPEN_STATUSES + ("review",):
            with bd.lock():
                cur = bd.get(t["id"])
                if cur.get("role") != old:
                    continue
                cur["role"] = new
                cur.setdefault("notes", []).append({"at": B.now(), "by": "ak", "text": f"role {old} -> {new} (the top chat)"})
                bd._write(cur)
            n += 1
    return n


def pop_migration_note(root: Path) -> str | None:
    """The one-time 'migrated' line for doctor; None once shown."""
    p = _note_path(root)
    try:
        text = p.read_text().strip()
        p.rename(p.with_suffix(".shown"))
        return text or None
    except OSError:
        return None


def shipped() -> list[str]:
    return CORE + OPTIONAL


def pack_of(name: str) -> str:
    return "core" if name in CORE else "optional" if name in OPTIONAL else "custom"


def template(name: str) -> str:
    """The shipped template text for a role (raw, with placeholders)."""
    path = PACK_DIR / f"{name}.md"
    if not path.is_file():
        raise KeyError(name)
    return path.read_text()


def common() -> str:
    return (PACK_DIR / "_common.md").read_text().strip()


def find_root(start: Path | None = None) -> Path:
    """The project root: nearest dir with .agentrykit/, else the git top level, else cwd."""
    here = (start or Path.cwd()).resolve()
    for d in [here, *here.parents]:
        if (d / STATE_DIR).is_dir():
            return d
    try:
        top = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=here,
                             capture_output=True, text=True, check=True).stdout.strip()
        if top:
            return Path(top)
    except (OSError, subprocess.CalledProcessError):
        pass
    return here


def load_config(root: Path) -> dict:
    """The project config as written, seen through the solo lead -> assistant migration."""
    path = root / STATE_DIR / "config.toml"
    if not path.is_file():
        return {}
    with path.open("rb") as f:
        from . import config as C
        return C._migrate_top_role(tomllib.load(f))


def context(cfg: dict, role: str) -> dict[str, str]:
    """Placeholder values for a role, from the config with safe defaults."""
    proj, cmds, limits = cfg.get("project", {}), cfg.get("commands", {}), cfg.get("limits", {})
    rcfg = cfg.get("roles", {}).get(role, {})
    models = cfg.get("models", {})
    appr = cfg.get("approvals", {})
    if isinstance(appr, dict) and appr:
        approvals = [k for k, v in appr.items() if v is True] or ["nothing (all off)"]
    elif isinstance(appr, list) and appr:
        approvals = [str(a) for a in appr]
    else:
        approvals = DEFAULT_APPROVALS
    return {
        "project": str(proj.get("name") or "this project"),
        "owner": str(proj.get("owner") or "the owner"),
        "main_branch": str(proj.get("main_branch") or "main"),
        "gate": str(cmds.get("gate") or "the gate"),
        "targeted_test": _niced(str(cmds.get("targeted_test") or cmds.get("test") or ""),
                                int((cfg.get("limits") or {}).get("test_nice", 15) or 0)) or "the project's tests",
        "release": str(cmds.get("release") or "") or "none",
        "deploy": str(cmds.get("deploy") or "") or "none",
        "subagents": str(limits.get("subagents_per_ticket", 3)),
        "model": str(rcfg.get("model") or models.get("default") or "opus"),
        "approvals": ", ".join(approvals),
        "solo": "1" if is_solo(cfg) else "",
        **machine_context(),
    }


def machine_context() -> dict[str, str]:
    """The [home] answers every brief uses: the browser add-on and the language ("" = off / as the owner writes)."""
    from . import registry
    try:
        home = registry.home()
    except registry.RegistryError:
        home = {}
    return {"ardia": "1" if home.get("browser") == "ardia" else "", "language": str(home.get("language") or "")}


def _niced(cmd: str, nice: int) -> str:
    """A worker's test command at `limits.test_nice`, so it yields the CPU to gates; one that already starts
    with nice is left as it is."""
    if not cmd or nice <= 0 or cmd.split(maxsplit=1)[0] == "nice":
        return cmd
    return f"nice -n {nice} {cmd}"


def render(text: str, ctx: dict[str, str]) -> str:
    """Fill {{key}} placeholders; {{common}} and logins.role_text first, so their own placeholders are filled too.
    `{{#k}}..{{/k}}` keeps its text when ctx[k] is non-empty, `{{^k}}..{{/k}}` when it is empty."""
    from . import logins
    for k, v in {"common": common(), **logins.get().role_text}.items():
        text = text.replace("{{" + k + "}}", v)
    text = _SECTION.sub(lambda m: m.group(3) if bool(ctx.get(m.group(2))) == (m.group(1) == "#") else "", text)
    return _PLACEHOLDER.sub(lambda m: ctx.get(m.group(1), m.group(0)), text)


def safety() -> str:
    """The safety rules block: appended to every rendered brief after every layer; overrides can't drop it."""
    return (PACK_DIR / "_safety.md").read_text().strip()


def shipped_hash(name: str) -> str:
    return hashlib.sha256(template(name).encode()).hexdigest()[:12]


def base_marker(source: str) -> str:
    return f"<!-- ak:base {source} {shipped_hash(source)} -->"


# ---- layers ----

def user_roles_dir() -> Path:
    env = os.environ.get("AGENTRYKIT_ROLES_DIR")
    from . import util
    return Path(env) if env else util.xdg_config_home() / util.APP / "roles"


def project_role_path(root: Path, name: str) -> Path:
    return root / STATE_DIR / "roles" / f"{name}.md"


def user_role_path(name: str) -> Path:
    return user_roles_dir() / f"{name}.md"


def layer_path(root: Path, layer: str, name: str) -> Path:
    return user_role_path(name) if layer == "user" else project_role_path(root, name)


def split_override(text: str) -> tuple[str, str, tuple[str, str] | None]:
    """(body, preferences, base) of an override file. base = (source role, shipped hash) or None."""
    text = _VIEW.sub("", text)            # the editor's read-only view, should a save ever keep it
    m = _BASE.search(text)
    base = (m.group(1), m.group(2)) if m else None
    text = _BASE.sub("", text)
    p = _PREFS.search(text)
    body, prefs = (text[:p.start()], text[p.end():]) if p else (text, "")
    prefs = "\n".join(ln for ln in prefs.splitlines() if ln.strip() not in ("-", "*"))
    return body.strip(), prefs.strip(), base


def layers(root: Path, name: str) -> list[dict]:
    """Every source of a role's text, lowest first: {layer, path, body, prefs, base}. Missing files skipped."""
    out = []
    try:
        out.append({"layer": "shipped", "path": PACK_DIR / f"{name}.md", "body": template(name).strip(),
                    "prefs": "", "base": None})
    except KeyError:
        pass
    for layer in LAYERS:
        for fname in (ALL, name):
            p = layer_path(root, layer, fname)
            if p.is_file():
                body, prefs, base = split_override(p.read_text())
                out.append({"layer": layer + (" (all roles)" if fname == ALL else ""), "path": p,
                            "body": "" if fname == ALL else body, "prefs": prefs, "base": base})
    return out


def compose(parts: list[dict]) -> str:
    bodies = [x for x in parts if x["body"]]
    if not bodies:
        raise KeyError("no body")
    text = bodies[-1]["body"]
    prefs = [x["prefs"] for x in parts if x["prefs"]]
    if prefs:
        text += f"\n\n{PREFS_HEADING}\n" + "\n".join(prefs)
    return text + "\n"


def ticket_prefs(t: dict | None) -> list[str]:
    """The ticket layer: notes that start with 'prefs:' (e.g. `ak board set T-5 --note "prefs: bullets only"`)."""
    out = []
    for n in (t or {}).get("notes") or []:
        text = str(n.get("text", "")).strip()
        if text.lower().startswith("prefs:"):
            out.append("- " + text[6:].strip())
    return out


def role_text(root: Path, name: str) -> str:
    """The role's text with every override layer applied (placeholders kept, no safety block)."""
    try:
        return compose(layers(root, name))
    except KeyError:
        raise KeyError(name) from None


def render_role(root: Path, name: str, cfg: dict | None = None, ticket: dict | None = None) -> str:
    cfg = load_config(root) if cfg is None else cfg
    text = role_text(root, name).rstrip()
    tp = ticket_prefs(ticket)
    if tp:
        text += "\n\n## For this ticket\n" + "\n".join(tp)
    return render(text + "\n\n" + safety() + "\n", context(cfg, name))


def stale_overrides(root: Path, name: str) -> list[dict]:
    """Full overrides whose shipped base changed since they were made (never touched; doctor warns)."""
    out = []
    for x in layers(root, name):
        if x["layer"] in LAYERS and x["body"] and x["base"]:
            src, h = x["base"]
            try:
                if shipped_hash(src) != h:
                    out.append({**x, "source": src})
            except KeyError:
                continue
    return out


def render_agent(root: Path, name: str, cfg: dict | None = None) -> str:
    """A Claude Code agent definition (.claude/agents/agentrykit-<name>.md) for a role."""
    cfg = load_config(root) if cfg is None else cfg
    rcfg = cfg.get("roles", {}).get(name, {})
    ctx = context(cfg, name)
    desc = DEFAULTS.get(name, {}).get("summary") or rcfg.get("summary") or f"{name} role"
    head = ["---", f"name: agentrykit-{name}",
            f"description: {ctx['project']} {name}: {desc}",
            f"model: {ctx['model']}"]
    effort = rcfg.get("effort") or cfg.get("models", {}).get("effort")
    if effort:
        head.append(f"effort: {effort}")
    head.append("---")
    return "\n".join(head) + "\n\n" + render_role(root, name, cfg).strip() + "\n"


def install(root: Path, names: list[str], force: bool = False, source: dict[str, str] | None = None) -> list[Path]:
    """Copy role templates into the project. Returns the files written. Existing files are kept unless force."""
    source = source or {}
    out = []
    for name in names:
        if not _NAME.match(name):
            raise ValueError(f"bad role name {name!r}: lowercase letters, digits, '-', max 32")
        dest = project_role_path(root, name)
        if dest.exists() and not force:
            continue
        src = source.get(name) or (name if name in shipped() else "developer")
        text = template(src)
        if src != name:
            text = re.sub(r"^# \w[\w-]* \(", f"# {name.capitalize()} (", text, count=1)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(text.rstrip() + "\n\n" + base_marker(src) + "\n")
        out.append(dest)
    return out


# ---- CLI ----

def _cmd_list(args) -> int:
    root = find_root()
    cfg = load_config(root)
    enabled = set(cfg.get("roles", {}))
    rdir = root / STATE_DIR / "roles"
    custom = sorted({p.stem for d in (rdir, user_roles_dir()) if d.is_dir() for p in d.glob("*.md")} - {ALL})
    names = shipped() + [n for n in custom if n not in shipped()]
    names += sorted(enabled - set(names))
    names.sort(key=lambda n: n not in enabled)   # enabled first, pack order kept
    print(f"{'role':<12} {'pack':<9} {'state':<10} summary")
    for n in names:
        state = "enabled" if n in enabled else "available"
        summary = DEFAULTS.get(n, {}).get("summary", "project role")
        print(f"{n:<12} {pack_of(n):<9} {state:<10} {summary}")
    print("change: ak roles enable <role> | disable <role> | new <name> --from <role>")
    return 0


def _cmd_add(args) -> int:
    root = find_root()
    if args.source and args.source not in shipped():
        print(f"unknown --from role {args.source!r}; shipped: {', '.join(shipped())}", file=sys.stderr)
        return 2
    try:
        written = install(root, [args.name], force=args.force,
                          source={args.name: args.source} if args.source else None)
    except ValueError as e:
        print(e, file=sys.stderr)
        return 2
    path = project_role_path(root, args.name)
    if not written:
        print(f"{path.relative_to(root)} already exists (use --force to overwrite)")
        return 0
    print(f"wrote {path.relative_to(root)}")
    if args.name not in load_config(root).get("roles", {}):
        kind = DEFAULTS.get(args.name, {}).get("kind", "team")
        print(f"enable it: ak config set roles.{args.name}.kind {kind}")
    return 0


def _layer_of(args, root: Path) -> str:
    if getattr(args, "user", False):
        return "user"
    if getattr(args, "project", False) or (root / STATE_DIR).is_dir():
        return "project"
    return "user"


def _short(p: Path) -> str:
    home = str(Path.home())
    s = str(p)
    return "~" + s[len(home):] if s.startswith(home + os.sep) else s


def _source_of(root: Path, name: str) -> str:
    """The shipped role a role's text descends from (itself, or the base its override recorded)."""
    if name in shipped():
        return name
    for x in reversed(layers(root, name)):
        if x["base"]:
            return x["base"][0]
    return "developer"


def new_role(root: Path, name: str, source: str, layer: str = "project", cap: int | None = None,
             enable: bool = True) -> Path:
    """Create custom role <name> from <source>'s current text (its body, renamed, with the base marker).
    Enables it in the project config when there is one. Raises ValueError on a bad or taken name."""
    if not _NAME.match(name) or name == "all":
        raise ValueError(f"bad role name {name!r}: lowercase letters, digits, '-', max 32")
    if name in shipped():
        raise ValueError(f"{name!r} is a shipped role; tune it with `ak roles edit {name}`")
    dest = layer_path(root, layer, name)
    if dest.exists():
        raise ValueError(f"{_short(dest)} already exists")
    parts = layers(root, source)
    bodies = [x for x in parts if x["body"]]
    if not bodies:
        raise ValueError(f"unknown --from role {source!r} (ak roles list)")
    body = re.sub(r"^# \w[\w-]* \(", f"# {name.capitalize()} (", bodies[-1]["body"], count=1)
    src = _source_of(root, source)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(body.rstrip() + "\n\n" + base_marker(src) + "\n")
    if enable and (root / STATE_DIR / "config.toml").is_file():
        cfg = load_config(root)
        if name not in cfg.get("roles", {}):
            _write_role_table(root, name, src, cfg.get("roles", {}).get(source, {}), cap if cap is not None else 1)
    return dest


def _write_role_table(root: Path, name: str, src: str, over: dict, cap: int) -> None:
    """roles.<name> in the project config: kind and merges from <src>'s defaults (or `over`), and cap."""
    from . import config as C
    sdef = {**C.role_defaults(src), "kind": DEFAULTS.get(src, {}).get("kind", "team"), **over}
    for key in ("kind", "merges"):
        v = sdef.get(key)
        C.set_key(root, f"roles.{name}.{key}", v if isinstance(v, str) else C.toml_value(v))
    C.set_key(root, f"roles.{name}.cap", str(cap))


OPEN_STATUSES = ("new", "triaged", "in-progress", "blocked")


def known(root: Path, name: str) -> bool:
    """A shipped role, or a custom one with a brief in the user or project layer."""
    return name in shipped() or any(x["body"] for x in layers(root, name))


def enable_role(root: Path, name: str, cap: int | None = None) -> bool:
    """Add roles.<name> to the project config (shipped defaults; a custom role takes its base role's).
    False when it was already enabled. Raises ValueError for an unknown role or a missing config.
    Dispatch and the watcher re-read the config every tick, so no restart is needed."""
    if not (root / STATE_DIR / "config.toml").is_file():
        raise ValueError("no .agentrykit/config.toml here (run `ak init` first)")
    if not known(root, name):
        raise ValueError(f"no role {name!r} (ak roles list; a custom one: ak roles new {name} --from developer)")
    migrate_top_role(root)   # a solo [roles.lead] must become [roles.assistant] before a lead is added beside it
    if name in load_config(root).get("roles", {}):
        return False
    src = _source_of(root, name)
    _write_role_table(root, name, src, {}, cap if cap is not None else int(DEFAULTS.get(src, {}).get("cap", 1)))
    return True


def open_tickets(root: Path, name: str) -> list[dict]:
    """Tickets for this role that are queued, in progress or blocked."""
    from . import board as B
    try:
        ts = B.board_for(root).all()
    except Exception:  # noqa: BLE001 - no board yet means no tickets
        return []
    return [t for t in ts if t.get("role") == name and t.get("status") in OPEN_STATUSES]


def disable_role(root: Path, name: str) -> dict | None:
    """Remove roles.<name> from the project config; returns its old settings (None if it was not enabled).
    The brief files are kept, so `ak roles enable` brings it back. The top chat (assistant, else lead) can't be
    disabled."""
    from . import config as C
    cfg = load_config(root)
    if name == top_role(cfg):
        raise ValueError(f"the {name} can't be disabled: it is the chat {cfg.get('project', {}).get('owner') or 'the owner'}"
                         " talks to (set lead.mode none to review yourself)")
    old = load_config(root).get("roles", {}).get(name)
    if old is None:
        return None
    C.unset_key(root, f"roles.{name}")
    return old


def _cmd_new(args) -> int:
    root = find_root()
    try:
        dest = new_role(root, args.name, args.source, _layer_of(args, root), args.cap)
    except ValueError as e:
        print(e, file=sys.stderr)
        return 2
    print(f"wrote {_short(dest)} (from {args.source}); tune it: ak roles edit {args.name}")
    if args.name in load_config(root).get("roles", {}):
        print(f"enabled: roles.{args.name} in .agentrykit/config.toml; dispatch picks up tickets with role {args.name}")
    return 0


def _cmd_enable(args) -> int:
    root = find_root()
    try:
        added = enable_role(root, args.name, args.cap)
    except ValueError as e:
        print(e, file=sys.stderr)
        return 2
    if not added:
        print(f"{args.name} is already enabled (settings: ak roles show {args.name} --layers)")
        return 0
    r = load_config(root)["roles"][args.name]
    how = "a long-lived chat" if r.get("kind") == "solo" else f"up to {r.get('cap')} at once, one chat per ticket"
    print(f"enabled {args.name} ({how}); dispatch picks it up on its next tick")
    return 0


def _cmd_disable(args) -> int:
    root = find_root()
    try:
        old = disable_role(root, args.name)
    except ValueError as e:
        print(e, file=sys.stderr)
        return 2
    if old is None:
        print(f"{args.name} is not enabled here")
        return 0
    print(f"disabled {args.name}; its brief files are kept (back: ak roles enable {args.name})")
    waiting = open_tickets(root, args.name)
    if waiting:
        print(f"warning: {len(waiting)} open {args.name} ticket(s) will wait until it is enabled again:")
        for t in waiting[:10]:
            print(f"  {t['id']:<7} {t['status']:<11} {t.get('title', '')[:60]}")
        if len(waiting) > 10:
            print(f"  ... and {len(waiting) - 10} more (ak board list --role {args.name})")
    return 0


def _cmd_show(args) -> int:
    root = find_root()
    if args.layers:
        return _show_layers(root, args.name)
    ticket = None
    if args.ticket:
        from . import board as B
        try:
            ticket = B.board_for(root).get(args.ticket)
        except Exception as e:  # noqa: BLE001 - a missing board/ticket is a usage error here
            print(f"ticket {args.ticket}: {e}", file=sys.stderr)
            return 2
    try:
        text = role_text(root, args.name) if args.raw else render_role(root, args.name, ticket=ticket)
    except KeyError:
        print(f"no role {args.name!r} (ak roles list)", file=sys.stderr)
        return 2
    sys.stdout.write(text if text.endswith("\n") else text + "\n")
    return 0


def _show_layers(root: Path, name: str) -> int:
    parts = layers(root, name)
    if not any(x["body"] for x in parts):
        print(f"no role {name!r} (ak roles list)", file=sys.stderr)
        return 2
    winner = [x for x in parts if x["body"]][-1]
    print(f"{name}: layers, lowest first")
    for x in parts:
        what = ["body" + (" (wins)" if x is winner else " (replaced)")] if x["body"] else []
        if x["prefs"]:
            what.append(f"preferences ({len(x['prefs'].splitlines())} lines)")
        print(f"  {x['layer']:<18} {_short(x['path'])}  {', '.join(what)}")
    print("  ticket             notes starting 'prefs:' (ak roles show --ticket T-n)")
    print(f"  safety             {_short(PACK_DIR / '_safety.md')}  always appended")
    r = load_config(root).get("roles", {}).get(name)
    if r is not None:
        keys = ("kind", "model", "effort", "cap", "tools", "skills", "mcp", "autocompact", "merges")
        from . import config as C
        print("settings: " + ", ".join(f"{k} {r[k] or '-'}" if isinstance(r[k], str) else f"{k} {C.toml_value(r[k])}"
                                       for k in keys if k in r) + f"  (ak roles set {name} <key> <value>)")
    else:
        print(f"settings: not enabled in this project (ak config set roles.{name}.kind team)")
    for x in stale_overrides(root, name):
        print(f"warning: shipped {x['source']} brief changed since your {x['layer']} override; ak roles diff {name}")
    return 0


def _editor() -> list[str] | None:
    ed = os.environ.get("VISUAL") or os.environ.get("EDITOR")
    if ed:
        return shlex.split(ed)
    return ["vi"] if sys.stdin.isatty() else None


def edit_view(root: Path, name: str, layer: str, prefs_only: bool) -> str:
    """The read-only block the editor shows first: the brief as the chat gets it (this project's values filled
    in) for 'your additions', or what each {{placeholder}} becomes for a whole-brief edit."""
    try:
        cfg = load_config(root)
    except Exception:  # noqa: BLE001 - no readable config: the placeholders stay as they are
        cfg = {}
    try:
        if prefs_only:
            what = "Your additions go below, under '## My preferences' (one '- ' line each)."
            shown = render_role(root, "developer" if name == ALL else name, cfg).rstrip()
            text = f"{what}\nThe brief the chat gets now, for reference:\n\n{shown}"
        else:
            ctx = context(cfg, name)
            keys = sorted(set(_PLACEHOLDER.findall(role_text(root, name))))
            text = ("You are editing the whole brief. {{name}} is filled in when a chat starts:\n"
                    + "\n".join(f"  {{{{{k}}}}} = {ctx.get(k, '(kept as is)') or '(empty)'}" for k in keys))
    except Exception:  # noqa: BLE001 - the editor still opens, without the view
        return ""
    return f"{VIEW_START} · {name} · {layer} layer\n{text.replace('-->', '- ->')}\n{VIEW_END}\n\n"


def add_preference(root: Path, layer: str, name: str, line: str) -> Path | None:
    """Append one '- line' to the layer's '## My preferences' block for <name> (or 'all'), without an editor.
    None when the line is already there. Raises ValueError on an unknown role or an empty line."""
    line = line.strip().lstrip("-* ").strip()
    if not line:
        raise ValueError("empty preference")
    fname = ALL if name == "all" else name
    if fname != ALL and not known(root, name):
        raise ValueError(f"no role {name!r} (ak roles list)")
    path = layer_path(root, layer, fname)
    text = path.read_text() if path.is_file() else ""
    _, have, _ = split_override(text)
    if f"- {line}" in have.splitlines():
        return None
    if not _PREFS.search(text):
        text = (text.rstrip() + "\n\n" if text.strip() else "") + PREFS_HEADING + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text.rstrip() + f"\n- {line}\n")
    return path


def _cmd_edit(args) -> int:
    root = find_root()
    layer = _layer_of(args, root)
    fname = ALL if args.name == "all" else args.name
    if args.add:
        try:
            path = add_preference(root, layer, args.name, args.add)
        except ValueError as e:
            print(e, file=sys.stderr)
            return 2
        print(f"already there: {args.add}" if path is None else
              f"added to {_short(path)} ({layer} layer): - {args.add.strip()}")
        return 0
    parts = layers(root, args.name) if fname != ALL else []
    if fname != ALL and not any(x["body"] for x in parts):
        print(f"no role {args.name!r} (ak roles list; a new one: ak roles new {args.name} --from developer)",
              file=sys.stderr)
        return 2
    path = layer_path(root, layer, fname)
    created = None
    if not path.exists():
        if args.prefs or fname == ALL:
            created = f"{PREFS_HEADING}\n- \n"
        else:
            body = [x for x in parts if x["body"]][-1]["body"]
            created = body.rstrip() + "\n\n" + base_marker(_source_of(root, args.name)) + "\n"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(created)
    ed = _editor()
    if not ed:
        print(f"no $EDITOR; edit {_short(path)} by hand")
        return 0
    mine = path.read_text()
    if args.prefs and not _PREFS.search(mine):
        mine = mine.rstrip() + f"\n\n{PREFS_HEADING}\n- \n"
    view = edit_view(root, args.name, layer, prefs_only=bool(args.prefs) or fname == ALL)
    path.write_text(view + mine)
    if not term.popup([*ed, str(path)], f"{args.name} · {layer} layer · save and close", cwd=root):
        subprocess.run([*ed, str(path)], check=False)   # outside tmux (or already in a popup): right here
    path.write_text(_VIEW.sub("", path.read_text(), count=1))
    if created is not None and path.read_text() == created:
        path.unlink()
        print(f"no change; {_short(path)} not kept")
        return 0
    check = "developer" if fname == ALL else args.name
    print(f"saved {_short(path)} ({layer} layer); check: ak roles show {check} --layers")
    return 0


def _cmd_reset(args) -> int:
    root = find_root()
    layer = _layer_of(args, root)
    path = layer_path(root, layer, ALL if args.name == "all" else args.name)
    if not path.is_file():
        print(f"no {layer} override for {args.name} ({_short(path)})")
        return 0
    path.unlink()
    print(f"removed {_short(path)}; {args.name} now uses the layers below it")
    return 0


def _cmd_diff(args) -> int:
    root = find_root()
    try:
        src = _source_of(root, args.name)
        old = template(src)
        if args.user or args.project:
            p = layer_path(root, "user" if args.user else "project", args.name)
            if not p.is_file():
                print(f"no override at {_short(p)}")
                return 0
            new, label = p.read_text(), _short(p)
        else:
            new, label = role_text(root, args.name), f"{args.name} (all layers)"
    except KeyError:
        print(f"no role {args.name!r} (ak roles list)", file=sys.stderr)
        return 2
    new = _BASE.sub("", new).rstrip() + "\n"
    diff = list(difflib.unified_diff(old.rstrip().splitlines(), new.rstrip().splitlines(),
                                     f"shipped/{src}.md", label, lineterm=""))
    print("\n".join(diff) if diff else f"{args.name}: same as the shipped {src} brief")
    stale = stale_overrides(root, args.name)
    for x in stale:
        if args.ack:
            text = _BASE.sub(base_marker(x["source"]), x["path"].read_text(), count=1)
            x["path"].write_text(text)
            print(f"marked {_short(x['path'])} as reviewed against the current shipped {x['source']} brief")
        else:
            print(f"note: the shipped {x['source']} brief changed since your {x['layer']} override; merge what you "
                  f"want, then `ak roles diff {args.name} --ack`")
    return 0


def _cmd_set(args) -> int:
    from . import config as C
    root = find_root()
    if args.key not in C.ROLE_SCHEMA:
        print(f"unknown role setting {args.key!r}; one of: {', '.join(C.ROLE_SCHEMA)}", file=sys.stderr)
        return 2
    if args.name not in load_config(root).get("roles", {}):
        print(f"role {args.name!r} is not enabled here (ak config set roles.{args.name}.kind team)", file=sys.stderr)
        return 2
    try:
        v = C.set_key(root, f"roles.{args.name}.{args.key}", args.value)
    except C.ConfigError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(f"roles.{args.name}.{args.key} = {C.toml_value(v)}")
    return 0


def seed_preferences(prefs: dict) -> list[Path]:
    """Write user-layer preferences: {role or 'all': [lines]}. Appends lines not already there; a full override's
    body is never touched. Returns the files changed."""
    out = []
    for role, lines in (prefs or {}).items():
        if isinstance(lines, str):
            lines = [lines]
        if not isinstance(lines, list) or not (role == "all" or _NAME.match(str(role))):
            continue
        path = user_role_path(ALL if role == "all" else role)
        text = path.read_text() if path.is_file() else ""
        _, have, _ = split_override(text)
        new = [f"- {str(x).strip().lstrip('- ')}" for x in lines if str(x).strip()]
        new = [x for x in new if x not in have.splitlines()]
        if not new:
            continue
        if not _PREFS.search(text):
            text = (text.rstrip() + "\n\n" if text.strip() else "") + PREFS_HEADING + "\n"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text.rstrip() + "\n" + "\n".join(new) + "\n")
        out.append(path)
    return out


def _layer_flags(p) -> None:
    g = p.add_mutually_exclusive_group()
    g.add_argument("--user", action="store_true", help="your layer, every project (~/.config/agentrykit/roles)")
    g.add_argument("--project", action="store_true", help="this project's layer (.agentrykit/roles; the default)")


def register(subparsers) -> None:
    p = subparsers.add_parser("roles", help="list, tune and create role briefs (docs/ROLES.md)")
    sub = p.add_subparsers(dest="roles_cmd", metavar="<list|enable|disable|new|add|show|edit|reset|diff|set|import>")
    ls = sub.add_parser("list", help="enabled and available roles, one line each")
    ls.set_defaults(func=_cmd_list)
    add = sub.add_parser("add", help="copy a role brief into .agentrykit/roles/")
    add.add_argument("name")
    add.add_argument("--from", dest="source", help="start from this shipped role (custom roles default to developer)")
    add.add_argument("--force", action="store_true", help="overwrite an existing file")
    add.set_defaults(func=_cmd_add)
    en = sub.add_parser("enable", help="turn a shipped or custom role on in this project")
    en.add_argument("name")
    en.add_argument("--cap", type=int, help="max chats of this role at once (default: the role's)")
    en.set_defaults(func=_cmd_enable)
    di = sub.add_parser("disable", help="turn a role off in this project (warns about its open tickets)")
    di.add_argument("name")
    di.set_defaults(func=_cmd_disable)
    sh = sub.add_parser("show", help="print a role brief, rendered with this project's config")
    sh.add_argument("name")
    sh.add_argument("--raw", action="store_true", help="print the layered text with placeholders")
    sh.add_argument("--layers", action="store_true", help="which file each part comes from, and the role's settings")
    sh.add_argument("--ticket", metavar="T-n", help="include that ticket's 'prefs:' notes")
    sh.set_defaults(func=_cmd_show)
    nw = sub.add_parser("new", help="a custom role, started from another role's current text")
    nw.add_argument("name")
    nw.add_argument("--from", dest="source", default="developer", help="role to start from (default developer)")
    nw.add_argument("--cap", type=int, help="max chats of this role at once (default 1)")
    _layer_flags(nw)
    nw.set_defaults(func=_cmd_new)
    ed = sub.add_parser("edit", help="open a layer's override in $EDITOR (created from the current text)")
    ed.add_argument("name", help="a role, or 'all' for preferences every role gets")
    ed.add_argument("--prefs", action="store_true", help="start an append-only '## My preferences' block instead")
    ed.add_argument("--add", metavar="TEXT", help="append one preference line, no editor (e.g. 'Ask for tests on every change')")
    _layer_flags(ed)
    ed.set_defaults(func=_cmd_edit)
    rs = sub.add_parser("reset", help="delete a layer's override")
    rs.add_argument("name")
    _layer_flags(rs)
    rs.set_defaults(func=_cmd_reset)
    df = sub.add_parser("diff", help="the role's text (or one layer) against the shipped brief")
    df.add_argument("name")
    df.add_argument("--ack", action="store_true", help="mark a changed shipped brief as reviewed (clears the doctor warning)")
    _layer_flags(df)
    df.set_defaults(func=_cmd_diff)
    st = sub.add_parser("set", help="one role setting: kind, model, effort, cap, tools, skills, mcp, autocompact, merges")
    st.add_argument("name")
    st.add_argument("key")
    st.add_argument("value")
    st.set_defaults(func=_cmd_set)
    from agentrykit import kit_import
    kit_import.add_roles_import(sub)
    p.set_defaults(func=lambda a: (p.print_help(), 0)[1])
