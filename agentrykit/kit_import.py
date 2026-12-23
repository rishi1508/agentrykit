"""Bring an existing team's role briefs, rules and caps into a project (docs/ROLES.md "Importing").

    ak roles import <dir|file>...   agent definitions (.md with a `name:` frontmatter) and role briefs
    ak rules import <md>...         rules files, kept verbatim in .agentrykit/rules/
    ak import caps <file>           'key=value  # comment' lines -> [roles.<r>].cap and [limits]

Every import is copy-in: the sources are only read. Text is kept byte for byte (a role's '## Learned'
lines too) and its sha256 is recorded in a manifest, so `verify_*` can prove nothing changed on the way.
Each command has --dry-run, prints a report, and is idempotent (a second run reports "unchanged").
A caps key the kit has no setting for is listed as engine-owned in the report, never dropped silently.
The cockpit runs all three from its import screen (key M) and shows the rules (key L).
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path

from agentrykit import util

IMPORT_DIR = "import"                     # .agentrykit/import/<kind>-report.json
ROLES_MANIFEST = "imported.json"          # .agentrykit/roles/imported.json
RULES_DIR = "rules"                       # .agentrykit/rules/<name>.md + imported.json
BRIEF_SEP = "\n\n<!-- ak:imported brief -->\n\n"
DEFAULT_MAP = {"manager": "lead"}
RULES_POINTER = "## Imported rules (full text in .agentrykit/rules/)"
_FRONT = re.compile(r"\A---\n(.*?)\n---\n", re.S)
_NAME = re.compile(r"^[a-z][a-z0-9-]{0,31}$")


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _kit(root: Path) -> Path:
    return util.kit_dir(root)


def _write_report(root: Path, kind: str, report: dict) -> Path:
    p = _kit(root) / IMPORT_DIR / f"{kind}-report.json"
    util.atomic_write(p, json.dumps(report, indent=2, sort_keys=True) + "\n")
    return p


def parse_map(pairs: list[str] | None, base: dict | None = None) -> dict[str, str]:
    out = dict(DEFAULT_MAP if base is None else base)
    for p in pairs or []:
        if "=" not in p:
            raise ValueError(f"--map wants old=new, got {p!r}")
        a, b = (x.strip() for x in p.split("=", 1))
        out[a] = b
    return out


# ---------------------------------------------------------------- roles

def frontmatter(text: str) -> tuple[dict[str, str], str] | None:
    """(fields, body) of a Claude Code agent file, or None when it has no frontmatter. Body is byte-exact."""
    m = _FRONT.match(text)
    if not m:
        return None
    fields = {}
    for ln in m.group(1).splitlines():
        if ":" in ln and not ln.startswith((" ", "\t")):
            k, v = ln.split(":", 1)
            fields[k.strip()] = v.strip().strip("'\"")
    return fields, text[m.end():]


def _files(paths: list[str]) -> list[Path]:
    out = []
    for p in map(Path, paths):
        if p.is_dir():
            out += sorted(x for x in p.glob("*.md") if x.is_file())
        elif p.is_file():
            out.append(p)
        else:
            raise ValueError(f"no such file or folder: {p}")
    return out


def _common_prefix(names: list[str]) -> str:
    """'acme-' when every agent name starts with it (two or more agents), else ''."""
    if len(names) < 2:
        return ""
    heads = {n.split("-", 1)[0] + "-" for n in names if "-" in n}
    return heads.pop() if len(heads) == 1 and all("-" in n for n in names) else ""


def plan_roles(paths: list[str], mapping: dict[str, str] | None = None, prefix: str | None = None) -> dict:
    """What `ak roles import` would write: {role: {agent, brief, fields}} plus skipped files."""
    mapping = DEFAULT_MAP if mapping is None else mapping
    agents, briefs, skipped = [], [], []
    for f in _files(paths):
        text = f.read_text()
        fm = frontmatter(text)
        if fm and fm[0].get("name"):
            agents.append((f, fm[0], fm[1], text))
        else:
            briefs.append((f, text))
    if prefix is None:
        prefix = _common_prefix([a[1]["name"] for a in agents])
    roles: dict[str, dict] = {}

    def role_of(raw: str) -> str:
        n = raw[len(prefix):] if prefix and raw.startswith(prefix) else raw
        return mapping.get(n, n)

    for f, fields, body, text in agents:
        name = role_of(fields["name"])
        if not _NAME.match(name) or name == "all":
            skipped.append({"file": str(f), "why": f"bad role name {name!r}"})
            continue
        if name in roles and roles[name].get("agent"):
            skipped.append({"file": str(f), "why": f"second agent file for {name}"})
            continue
        roles.setdefault(name, {})["agent"] = {"file": str(f), "body": body, "source_sha256": sha(text),
                                               "body_sha256": sha(body)}
        roles[name]["fields"] = fields
    for f, text in briefs:
        name = role_of(f.stem.lower())
        if not _NAME.match(name) or name == "all":
            skipped.append({"file": str(f), "why": f"bad role name {name!r}"})
            continue
        if roles.get(name, {}).get("brief"):
            skipped.append({"file": str(f), "why": f"second brief for {name}"})
            continue
        roles.setdefault(name, {})["brief"] = {"file": str(f), "body": text, "source_sha256": sha(text),
                                               "body_sha256": sha(text)}
    return {"roles": roles, "skipped": skipped, "prefix": prefix}


def compose_role(entry: dict) -> tuple[str, list[dict]]:
    """The override file's text and where each verbatim part sits in it."""
    text, parts = "", []
    for kind in ("agent", "brief"):
        part = entry.get(kind)
        if not part:
            continue
        if text:
            text = text.rstrip("\n") + BRIEF_SEP
        parts.append({"kind": kind, "file": part["file"], "offset": len(text), "length": len(part["body"]),
                      "sha256": part["body_sha256"], "source_sha256": part["source_sha256"]})
        text += part["body"]
    if not text.endswith("\n"):
        text += "\n"
    return text, parts


def _apply(root: Path, key: str, value: str, dry: bool) -> None:
    """Set one config key, or (dry) check it would validate. Raises on a bad value."""
    from agentrykit import config as C
    if not dry:
        C.set_key(root, key, value)
        return
    v = C.parse_value(key, value)
    raw = C.parse_file(util.config_path(root))
    C._set_in(raw, key, v)
    errs, _ = C.validate(C.Config(data=C._deep_merge(C.default_tree(roles=()), raw), root=root, raw=raw))
    if errs:
        raise C.ConfigError("; ".join(errs))


def _set_role_key(root: Path, name: str, key: str, value: str, report: dict, dry: bool) -> None:
    try:
        _apply(root, f"roles.{name}.{key}", value, dry)
        report["settings"].append({"key": f"roles.{name}.{key}", "value": value})
    except Exception as e:  # noqa: BLE001 - every refusal is listed, never dropped
        report["rejected"].append({"key": f"roles.{name}.{key}", "value": value, "why": str(e)})


def _replaceable(root: Path, name: str, text: str, manifest: dict) -> bool:
    """An earlier import's file, or the untouched shipped copy `ak init` / `ak roles add` wrote."""
    from agentrykit import roles as R
    if manifest.get(name, {}).get("sha256") == sha(text):
        return True
    body, prefs, base = R.split_override(text)
    try:
        return bool(base) and not prefs and body == R.template(base[0]).strip()
    except KeyError:
        return False


def import_roles(root: Path, paths: list[str], *, mapping: dict | None = None, prefix: str | None = None,
                 dry_run: bool = False, force: bool = False, enable: bool = True) -> dict:
    from agentrykit import roles as R
    plan = plan_roles(paths, mapping, prefix)
    has_cfg = util.config_path(root).is_file()
    cfg_roles = R.load_config(root).get("roles", {}) if has_cfg else {}
    manifest_path = _kit(root) / "roles" / ROLES_MANIFEST
    manifest = json.loads(manifest_path.read_text()) if manifest_path.is_file() else {}
    report = {"kind": "roles", "dry_run": dry_run, "prefix": plan["prefix"], "roles": [], "skipped": plan["skipped"],
              "settings": [], "rejected": [], "warnings": []}
    for name, entry in sorted(plan["roles"].items()):
        text, parts = compose_role(entry)
        dest = R.project_role_path(root, name)
        custom = name not in R.shipped()
        row = {"role": name, "file": str(dest.relative_to(root)), "custom": custom, "bytes": len(text.encode()),
               "parts": parts}
        if R._PREFS.search(text):
            report["warnings"].append(f"{name}: has a '## My preferences' heading; the kit reads what follows it "
                                      "as preference lines")
        if dest.is_file() and dest.read_text() == text:
            row["action"] = "unchanged"
        elif dest.is_file() and not force and not _replaceable(root, name, dest.read_text(), manifest):
            row["action"] = "kept (a hand-made override is there; --force replaces it)"
            report["roles"].append(row)
            continue
        else:
            row["action"] = "replace" if dest.is_file() else "create"
            if not dry_run:
                util.atomic_write(dest, text)
        manifest[name] = {"sha256": sha(text), "parts": parts}
        if has_cfg and enable and name not in cfg_roles:
            row["enabled"] = True
            if not dry_run:
                R._write_role_table(root, name, name if not custom else "developer", {}, 1)
        fields = entry.get("fields") or {}
        for key in ("model", "effort", "tools"):
            if fields.get(key) and has_cfg and (name in cfg_roles or enable):
                _set_role_key(root, name, key, fields[key], report, dry_run)
        report["roles"].append(row)
    if not dry_run and plan["roles"]:
        util.atomic_write(manifest_path, json.dumps(manifest, indent=2, sort_keys=True) + "\n")
        report["report"] = str(_write_report(root, "roles", report).relative_to(root))
    return report


def imported_roles(root: Path) -> dict:
    p = _kit(root) / "roles" / ROLES_MANIFEST
    try:
        return json.loads(p.read_text()) if p.is_file() else {}
    except (OSError, ValueError):
        return {}


def is_imported(root: Path, name: str) -> bool:
    """True while the role's project file still holds the text an import wrote (doctor relaxes size for it)."""
    m = imported_roles(root).get(name)
    if not m:
        return False
    from agentrykit import roles as R
    p = R.project_role_path(root, name)
    return p.is_file() and all(_part_ok(p.read_text(), x) for x in m.get("parts", [])) if m.get("parts") else False


def _part_ok(text: str, part: dict) -> bool:
    return sha(text[part["offset"]:part["offset"] + part["length"]]) == part["sha256"]


def verify_roles(root: Path) -> list[dict]:
    """Each imported part: still byte-equal in the project file, and (when the source is still there) to it."""
    from agentrykit import roles as R
    out = []
    for name, m in sorted(imported_roles(root).items()):
        p = R.project_role_path(root, name)
        text = p.read_text() if p.is_file() else ""
        for part in m.get("parts", []):
            src = Path(part["file"])
            row = {"role": name, "kind": part["kind"], "file": part["file"], "in_project": _part_ok(text, part)}
            if src.is_file():
                s = src.read_text()
                body = frontmatter(s)[1] if part["kind"] == "agent" and frontmatter(s) else s
                row["source_equal"] = sha(body) == part["sha256"]
            out.append(row)
    return out


# ---------------------------------------------------------------- rules

def _rules_dir(root: Path) -> Path:
    return _kit(root) / RULES_DIR


def rule_name(path: Path) -> str:
    n = re.sub(r"[^a-z0-9-]+", "-", path.stem.lower()).strip("-")
    return n or "rules"


def import_rules(root: Path, paths: list[str], *, dry_run: bool = False) -> dict:
    d = _rules_dir(root)
    man_p = d / "imported.json"
    manifest = json.loads(man_p.read_text()) if man_p.is_file() else {}
    report = {"kind": "rules", "dry_run": dry_run, "files": []}
    for src in _files(paths):
        text = src.read_text()
        name = rule_name(src)
        dest = d / f"{name}.md"
        action = "unchanged" if dest.is_file() and dest.read_text() == text else \
            "replace" if dest.is_file() else "create"
        if action != "unchanged" and not dry_run:
            util.atomic_write(dest, text)
        manifest[name] = {"source": str(src), "sha256": sha(text), "bytes": len(text.encode())}
        report["files"].append({"name": name, "file": str(dest.relative_to(root)), "source": str(src),
                                "sha256": sha(text), "bytes": len(text.encode()), "action": action})
    rules_md = _kit(root) / "rules.md"
    if report["files"]:
        cur = rules_md.read_text() if rules_md.is_file() else ""
        new = pointer_text(cur, sorted(set(manifest) | {f["name"] for f in report["files"]}))
        report["rules_md"] = "unchanged" if new == cur else "pointer added"
        if not dry_run:
            if new != cur:
                util.atomic_write(rules_md, new)
            util.atomic_write(man_p, json.dumps(manifest, indent=2, sort_keys=True) + "\n")
            report["report"] = str(_write_report(root, "rules", report).relative_to(root))
    return report


def pointer_text(rules_md: str, names: list[str]) -> str:
    """rules.md with one short section naming the imported files (replaced in place on a re-import)."""
    lines = [RULES_POINTER] + [f"- .agentrykit/rules/{n}.md" for n in names]
    block = "\n".join(lines) + "\n"
    i = rules_md.find(RULES_POINTER)
    if i < 0:
        return (rules_md.rstrip() + "\n\n" if rules_md.strip() else "") + block
    j = rules_md.find("\n## ", i + 1)
    return rules_md[:i] + block + (rules_md[j + 1:] if j >= 0 else "")


def rules_files(root: Path) -> list[Path]:
    """rules.md first, then every imported rules file."""
    out = [p for p in [_kit(root) / "rules.md"] if p.is_file()]
    d = _rules_dir(root)
    return out + (sorted(d.glob("*.md")) if d.is_dir() else [])


def verify_rules(root: Path) -> list[dict]:
    d = _rules_dir(root)
    man_p = d / "imported.json"
    out = []
    for name, m in sorted((json.loads(man_p.read_text()) if man_p.is_file() else {}).items()):
        p = d / f"{name}.md"
        row = {"name": name, "in_project": p.is_file() and sha(p.read_text()) == m["sha256"]}
        if Path(m["source"]).is_file():
            row["source_equal"] = sha(Path(m["source"]).read_text()) == m["sha256"]
        out.append(row)
    return out


# ---------------------------------------------------------------- caps

def parse_caps(text: str) -> list[dict]:
    """'key=value  # comment' lines, in order. Lines that are not key=value are kept as 'unparsed'."""
    out = []
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        body, _, comment = line.partition("#")
        if "=" not in body:
            out.append({"line": n, "key": None, "raw": raw})
            continue
        k, v = (x.strip() for x in body.split("=", 1))
        out.append({"line": n, "key": k, "value": v, "comment": comment.strip(), "raw": raw})
    return out


def caps_target(key: str, roles: set[str], extra: dict[str, str]) -> str | None:
    """The kit setting a caps key maps to, or None (engine-owned). `extra` (--map) wins."""
    from agentrykit import config as C
    if key in extra:
        t = extra[key]
        return None if t in ("", "engine") else t
    name = DEFAULT_MAP.get(key, key)
    if name in roles:
        return f"roles.{name}.cap"
    cands = [f"limits.{key}"]
    if key == "mem_min_gb":
        cands.append("limits.mem_floor_gb")
    m = re.fullmatch(r"heavy_limit_(\w+)", key)
    if m:
        cands.append(f"limits.{'heavy' if m.group(1) == 'other' else m.group(1)}_max_hold_min")
    m = re.fullmatch(r"heavy_(\w+)_max", key)
    if m:
        cands.append(f"limits.{m.group(1)}_slots")
    return next((c for c in cands if c in C.SCHEMA), None)


def import_caps(root: Path, path: str, *, mapping: list[str] | None = None, dry_run: bool = False) -> dict:
    from agentrykit import roles as R
    extra = parse_map(mapping, base={})
    if not util.config_path(root).is_file():
        raise ValueError("no .agentrykit/config.toml here (run `ak init` first)")
    enabled = set(R.load_config(root).get("roles", {}))
    src = Path(path)
    text = src.read_text()
    report = {"kind": "caps", "dry_run": dry_run, "source": str(src), "source_sha256": sha(text),
              "mapped": [], "engine_owned": [], "rejected": [], "unparsed": []}
    known = enabled | set(R.shipped()) | {DEFAULT_MAP.get(k, k) for k in DEFAULT_MAP}
    for e in parse_caps(text):
        if e["key"] is None:
            report["unparsed"].append({"line": e["line"], "raw": e["raw"]})
            continue
        row = {"line": e["line"], "key": e["key"], "value": e["value"], "comment": e["comment"]}
        target = caps_target(e["key"], known, extra)
        if target is None:
            report["engine_owned"].append(row)
            continue
        row["setting"] = target
        if target.startswith("roles.") and target.split(".")[1] not in enabled:
            report["rejected"].append({**row, "why": f"role {target.split('.')[1]} is not enabled here "
                                                     "(ak roles import / ak roles enable first)"})
            continue
        try:
            _apply(root, target, e["value"], dry_run)
            report["mapped"].append(row)
        except Exception as ex:  # noqa: BLE001 - listed, never a silent fallback
            report["rejected"].append({**row, "why": str(ex)})
    if not dry_run:
        report["report"] = str(_write_report(root, "caps", report).relative_to(root))
    return report


# ---------------------------------------------------------------- output

def format_report(r: dict) -> str:
    head = f"{r['kind']} import" + (" (dry run: nothing written)" if r.get("dry_run") else "")
    out = [head]
    if r["kind"] == "roles":
        for x in r["roles"]:
            parts = " + ".join(f"{p['kind']} {p['length']}B sha {p['sha256'][:12]}" for p in x["parts"])
            out.append(f"  {x['role']:<12} {x['action']}{' (custom role)' if x['custom'] else ''}"
                       f"{', enabled' if x.get('enabled') else ''}: {parts}")
        for s in r["settings"]:
            out.append(f"  set {s['key']} = {s['value']}")
    elif r["kind"] == "rules":
        for x in r["files"]:
            out.append(f"  {x['file']}  {x['action']}  {x['bytes']}B sha {x['sha256'][:12]}  (from {x['source']})")
        if r.get("rules_md"):
            out.append(f"  rules.md: {r['rules_md']}")
    else:
        out.append(f"  mapped {len(r['mapped'])}, engine-owned {len(r['engine_owned'])}, "
                   f"rejected {len(r['rejected'])}, unparsed {len(r['unparsed'])}")
        for x in r["mapped"]:
            out.append(f"  {x['key']} = {x['value']}  ->  {x['setting']}")
        for x in r["engine_owned"]:
            out.append(f"  {x['key']} = {x['value']}  ->  engine-owned (no kit setting; kept in the report)")
        for x in r["unparsed"]:
            out.append(f"  line {x['line']}: not key=value: {x['raw'].strip()}")
    for x in r.get("rejected", []):
        out.append(f"  REJECTED {x['key']} = {x['value']}: {x['why']}")
    for x in r.get("skipped", []):
        out.append(f"  skipped {x['file']}: {x['why']}")
    for w in r.get("warnings", []):
        out.append(f"  warning: {w}")
    if r.get("report"):
        out.append(f"  report: {r['report']}")
    return "\n".join(out)


def _root() -> Path:
    root = util.find_project_root()
    if not root:
        raise ValueError("not inside a project with .agentrykit/ (ak init)")
    return Path(root)


def _run(fn, as_json: bool) -> int:
    try:
        r = fn()
    except (ValueError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(json.dumps(r, indent=2, sort_keys=True) if as_json else format_report(r))
    return 1 if r.get("rejected") else 0


def cmd_roles_import(a) -> int:
    return _run(lambda: import_roles(_root(), a.paths, mapping=parse_map(a.map), prefix=a.prefix,
                                     dry_run=a.dry_run, force=a.force, enable=not a.no_enable), a.json)


def cmd_rules_import(a) -> int:
    return _run(lambda: import_rules(_root(), a.paths, dry_run=a.dry_run), a.json)


def cmd_caps_import(a) -> int:
    return _run(lambda: import_caps(_root(), a.file, mapping=a.map, dry_run=a.dry_run), a.json)


def _cmd_rules_list(a) -> int:
    root = _root()
    for p in rules_files(root):
        print(f"{p.relative_to(root)}  ~{util.estimate_tokens(p.read_text())} tokens")
    return 0


def _cmd_rules_show(a) -> int:
    root = _root()
    for p in rules_files(root):
        if a.name in (None, p.stem):
            print(f"==> {p.relative_to(root)}\n{p.read_text()}")
    return 0


def _cmd_verify(a) -> int:
    root = _root()
    rows = [{"what": "role", **x} for x in verify_roles(root)] + [{"what": "rules", **x} for x in verify_rules(root)]
    bad = [x for x in rows if not x["in_project"] or x.get("source_equal") is False]
    if a.json:
        print(json.dumps(rows, indent=2))
    else:
        for x in rows:
            print(f"{'BAD' if x in bad else 'ok '} {x['what']} {x.get('role') or x.get('name')} {x.get('kind', '')}".rstrip())
        print(f"{len(rows) - len(bad)}/{len(rows)} verbatim")
    return 1 if bad else 0


def add_roles_import(sub) -> None:
    """`ak roles import` (called from roles.register)."""
    p = sub.add_parser("import", help="agent .md files and briefs -> project role overrides, verbatim")
    p.add_argument("paths", nargs="+", help="folders or .md files (agent definitions and role briefs)")
    p.add_argument("--map", action="append", metavar="OLD=NEW", help="rename a role (manager=lead is built in)")
    p.add_argument("--prefix", help="strip this from agent names (default: their shared 'x-' prefix)")
    p.add_argument("--force", action="store_true", help="replace an override made by hand")
    p.add_argument("--no-enable", action="store_true", help="do not add [roles.<name>] to the config")
    p.add_argument("--dry-run", action="store_true", help="report only, write nothing")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_roles_import)


def _import_parser(subparsers):
    """The shared `ak import` command: reuse it when another module registered it first."""
    p = subparsers.choices.get("import")
    if p is None:
        p = subparsers.add_parser("import", help="bring another setup's data into this project")
    sub = next((a for a in p._actions if a.__class__.__name__ == "_SubParsersAction"), None)
    if sub is None:
        sub = p.add_subparsers(dest="import_cmd", metavar="<what>")
        p.set_defaults(func=lambda a: (p.print_help(), 0)[1])
    return sub


def cmd_chats_import(a) -> int:
    """`ak import chats <file>`: another setup's solo chats become the roles' own chats."""
    from agentrykit import account as A
    from agentrykit import board as B
    from agentrykit import share
    try:
        root = _root()
        cfg = B.kit_config(root)
        accts = [Path(d).expanduser() for d in A.allowed_dirs(cfg)]
        if not accts:
            raise ValueError(f"no Claude login is chosen to put the chats in; {A.HOW}")
        rep = share.import_chats(B.kit_state_dir(root), accts, root, Path(a.file).read_text(),
                                 mapping=parse_map(a.role_map, DEFAULT_MAP), force=a.force, dry_run=a.dry_run)
    except (ValueError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(json.dumps(rep, indent=2, sort_keys=True) if a.json else share.format_import(rep))
    bad = rep["rejected"] or rep["conflicts"] or any(len(r.get("inodes") or [0]) > 1 for r in rep["chats"])
    return 1 if bad else 0


def register(subparsers) -> None:
    sub = _import_parser(subparsers)
    ch = sub.add_parser("chats", help="'role session-id' lines -> each role resumes that chat")
    ch.add_argument("file")
    ch.add_argument("--role-map", action="append", metavar="OLD=NEW", help="rename a role (default manager=lead)")
    ch.add_argument("--force", action="store_true", help="replace a chat id the kit already holds for the role")
    ch.add_argument("--dry-run", action="store_true")
    ch.add_argument("--json", action="store_true")
    ch.set_defaults(func=cmd_chats_import)
    c = sub.add_parser("caps", help="'key=value # comment' caps file -> role caps and [limits]; the rest listed")
    c.add_argument("file")
    c.add_argument("--map", action="append", metavar="KEY=SETTING",
                   help="map a key to a kit setting (or 'engine' to leave it to the old engine)")
    c.add_argument("--dry-run", action="store_true")
    c.add_argument("--json", action="store_true")
    c.set_defaults(func=cmd_caps_import)
    v = sub.add_parser("verify-text", help="imported roles and rules still byte-equal to their sources")
    v.add_argument("--json", action="store_true")
    v.set_defaults(func=_cmd_verify)

    r = subparsers.add_parser("rules", help="the project's rules: list, show, import (cockpit key L)")
    rs = r.add_subparsers(dest="rules_cmd", metavar="<list|show|import>")
    ls = rs.add_parser("list", help="rules.md and each imported rules file")
    ls.set_defaults(func=_cmd_rules_list)
    sh = rs.add_parser("show", help="print the rules (one file by name)")
    sh.add_argument("name", nargs="?")
    sh.set_defaults(func=_cmd_rules_show)
    im = rs.add_parser("import", help="copy rules files verbatim into .agentrykit/rules/ (rules.md points to them)")
    im.add_argument("paths", nargs="+")
    im.add_argument("--dry-run", action="store_true")
    im.add_argument("--json", action="store_true")
    im.set_defaults(func=cmd_rules_import)
    r.set_defaults(func=_cmd_rules_list)


# ---------------------------------------------------------------- cockpit screen (key M)

def open_screen(root: Path, ask=input, out=None) -> int:
    """Pick roles / rules / caps, give paths, see the dry run, then apply on 'y'. No shell needed."""
    out = out or sys.stdout
    w = out.write
    w("Import into this project\n  1  role briefs (agent .md files and briefs)\n  2  rules files\n"
      "  3  caps file (key=value)\n  Enter  back\n")
    choice = ask("which? ").strip()
    if choice not in ("1", "2", "3"):
        return 0
    paths = ask("paths (space-separated folders or files): ").split()
    if not paths:
        return 0
    try:
        run = {"1": lambda d: import_roles(root, paths, dry_run=d),
               "2": lambda d: import_rules(root, paths, dry_run=d),
               "3": lambda d: import_caps(root, paths[0], dry_run=d)}[choice]
        w(format_report(run(True)) + "\n")
        if ask("apply this? [y/N] ").strip().lower() != "y":
            w("nothing written\n")
        else:
            w(format_report(run(False)) + "\n")
    except (ValueError, OSError) as e:
        w(f"error: {e}\n")
    ask("Enter to go back ")
    return 0
