"""The user profile, ~/.config/agentrykit/profile.toml.

Personal preferences only (who you are to the agents, models, approvals, report style, the roles you
usually want). Nothing about one project, no emails, no tokens. The first `ak init` on a machine saves
it; every later `ak init` reuses it and asks nothing. Keys and validation are the project config's,
limited to config.PROFILE_KEYS.
"""
from __future__ import annotations

import json
import os
import sys
import tomllib
from pathlib import Path
from typing import Any

from . import config as C
from . import util

HEADER = ("# AgentryKit profile: your preferences for every project on this machine.\n"
          "# Written by the first `ak init`; change with `ak profile set <key> <value>`.\n")


class ProfileError(C.ConfigError):
    pass


def path() -> Path:
    env = os.environ.get("AGENTRYKIT_PROFILE")
    return Path(env) if env else util.xdg_config_home() / util.APP / "profile.toml"


def _flatten(tree: dict, prefix: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in tree.items():
        key = f"{prefix}{k}"
        if isinstance(v, dict) and not (C.field_for(key) and C.field_for(key).type == "table"):
            out.update(_flatten(v, key + "."))
        else:
            out[key] = v
    return out


def _check(key: str, v: Any) -> list[str]:
    if key == "roles.enabled":
        ok = isinstance(v, list) and all(isinstance(x, str) and x for x in v)
        return [] if ok else ["roles.enabled: expected a list of role names"]
    f = C.field_for(key) or C.PROFILE_ONLY.get(key)
    return C._check(key, f, v) if f else [f"{key}: unknown key"]


def from_tree(tree: dict, warn: list[str] | None = None) -> dict:
    """Keep only PROFILE_KEYS (valid values) from a config-shaped tree. `roles.<r>` tables become roles.enabled."""
    flat = _flatten({k: v for k, v in tree.items() if k != "roles"})
    roles = tree.get("roles") or {}
    if isinstance(roles, dict):
        if "enabled" in roles:
            flat["roles.enabled"] = roles["enabled"]
        elif roles and all(isinstance(v, dict) for v in roles.values()):
            flat["roles.enabled"] = list(roles)
    out: dict = {}
    for key, v in flat.items():
        if not C.is_profile_key(key):
            if warn is not None:
                warn.append(f"{key} is not a profile key (ignored)")
            continue
        errs = _check(key, v)
        if errs:
            if warn is not None:
                warn += errs
            continue
        C._set_in(out, key, v)
    return out


def load(warn: list[str] | None = None) -> dict:
    """The profile as a nested dict; {} when there is none. Unknown or bad keys are dropped."""
    p = path()
    if not p.is_file():
        return {}
    try:
        raw = tomllib.loads(p.read_text())
    except (OSError, tomllib.TOMLDecodeError) as e:
        msg = f"profile {p} unreadable, ignored: {e}"
        if warn is not None:
            warn.append(msg)
        else:
            print(f"warning: {msg}", file=sys.stderr)
        return {}
    w: list[str] = []
    prof = from_tree(raw, w)
    if warn is not None:
        warn += w
    else:
        for m in w:
            print(f"warning: profile: {m}", file=sys.stderr)
    return prof


def dumps(tree: dict) -> str:
    lines = [HEADER]
    for sec, body in tree.items():
        if not isinstance(body, dict) or not body:
            continue
        lines.append(f"[{C._key(sec)}]")
        for k, v in body.items():
            lines.append(f"{C._key(k)} = {C.toml_value(v)}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def save(tree: dict) -> Path:
    clean = from_tree(tree)
    text = dumps(clean)
    tomllib.loads(text)    # never write something we cannot read back
    return util.atomic_write(path(), text, mode=0o600)


def get(key: str) -> Any:
    return C._get_in(load(), key)


def _owner_key(key: str | None) -> None:
    """Keys that loosen the guard (approvals.*, ...) seed every later `ak init`: the owner's alone, never a
    chat's, even with its variables scrubbed. key None = the whole profile."""
    from . import owner, settings
    role = owner.chat_role()
    if role in settings.TOP_CHAT_ROLES and owner.in_47() and owner.top_chat_role():
        return                         # 47 mode: the top chat changes it for the owner (launch.mode47=true: set_key)
    if role and (key is None or settings.human_only(key)):
        what = f"{key} in the profile" if key else "importing or resetting the profile"
        raise ProfileError(f"{what} is for the owner, in their own terminal (this runs inside "
                           f"{'a chat' if role == 'chat' else 'the ' + role + ' chat'}); ask them in your ticket"
                           f"{owner.note_47()}")


def set_key(key: str, text: str) -> Any:
    _owner_key(key)
    if not C.is_profile_key(key):
        raise ProfileError(f"{key} is not a profile key; profile keys: {', '.join(C.PROFILE_KEYS)} "
                           "(project settings go in `ak config set`)")
    v = [x.strip() for x in text.split(",") if x.strip()] if key == "roles.enabled" and not text.strip().startswith("[") \
        else C.parse_value(key if key != "roles.enabled" else "launch.setting_sources", text)
    errs = _check(key, v)
    if errs:
        raise ProfileError("; ".join(errs))
    from . import owner
    if key == "launch.mode47" and v is True and owner.chat_role() and (why := owner.mode47_on_refusal()):
        raise ProfileError(why)                             # 47 mode: the top chat may turn it off, never on
    with util.file_lock(path().with_suffix(".lock")):
        prof = load()
        C._set_in(prof, key, v)
        save(prof)
    _mode47_copy(key, bool(v))
    return v


def _mode47_copy(key: str, value: bool | None) -> None:
    """launch.mode47 typed by the owner at their own terminal: the machine default the guard reads."""
    from . import owner
    if key == "launch.mode47" and owner.refusal(key) is None:
        from . import ownerstate
        ownerstate.set_mode47(None, value)


def unset_key(key: str) -> bool:
    _owner_key(key)
    with util.file_lock(path().with_suffix(".lock")):
        prof = load()
        parts = key.split(".")
        sec = prof.get(parts[0])
        if not isinstance(sec, dict) or parts[-1] not in sec or len(parts) != 2:
            return False
        del sec[parts[-1]]
        save(prof)
    _mode47_copy(key, None)
    return True


def import_project(root: Path) -> dict:
    """The profile keys of an existing project's .agentrykit/config.toml (its raw file, not defaults)."""
    cfg = C.load(root, required=True)
    return from_tree(cfg.raw)


def import_file(p: Path) -> dict:
    try:
        return from_tree(tomllib.loads(Path(p).read_text()))
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise ProfileError(f"{p}: {e}") from None


def apply(tree: dict, prof: dict) -> dict:
    """Overlay profile values onto a config tree (roles.enabled picks the role tables, keeping their bodies)."""
    out = C._deep_merge(tree, {k: v for k, v in prof.items() if k not in ("roles", "kit")})    # kit.*: PROFILE_ONLY
    enabled = (prof.get("roles") or {}).get("enabled")
    if enabled:
        have = out.get("roles") or {}
        out["roles"] = {r: have.get(r, C.role_defaults(r)) for r in enabled}
    return out


# ---------- CLI ----------

def _fmt(v: Any) -> str:
    return v if isinstance(v, str) else C.toml_value(v)


def cmd_show(a) -> int:
    prof = load()
    if a.json:
        print(json.dumps(prof, indent=2))
    elif not prof:
        print(f"no profile yet ({path()}); `ak init` writes one, or `ak profile set <key> <value>`")
    else:
        print(dumps(prof), end="")
    return 0


def cmd_get(a) -> int:
    try:
        print(_fmt(get(a.key)))
        return 0
    except KeyError:
        print(f"{a.key}: not set in the profile", file=sys.stderr)
        return 1


def cmd_set(a) -> int:
    v = set_key(a.key, a.value)
    print(f"{a.key} = {_fmt(v)}  (profile {path()})")
    return 0


def cmd_unset(a) -> int:
    print(f"{a.key}: {'removed' if unset_key(a.key) else 'was not set'}")
    return 0


def cmd_path(a) -> int:
    print(path())
    return 0


def _role_preferences(p: Path) -> dict:
    """[role_preferences] of an import file: {role or 'all': [lines]}, seeded as user role overrides."""
    try:
        v = tomllib.loads(p.read_text()).get("role_preferences")
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    return v if isinstance(v, dict) else {}


def cmd_import(a) -> int:
    _owner_key(None)
    got = import_project(Path(a.from_project)) if a.from_project else import_file(Path(a.src))
    seeded = []
    if a.src:
        from . import roles as R
        seeded = R.seed_preferences(_role_preferences(Path(a.src)))
        for f in seeded:
            print(f"role preferences -> {f}")
    if not got:
        if seeded:
            return 0
        print("nothing to import (no profile keys found)")
        return 1
    with util.file_lock(path().with_suffix(".lock")):
        merged = C._deep_merge(load(), got)
        save(merged)
    n = len(_flatten({k: v for k, v in got.items() if k != "roles"})) + (1 if "roles" in got else 0)
    print(f"imported {n} key(s) into {path()}")
    return 0


def cmd_reset(a) -> int:
    _owner_key(None)
    p = path()
    if p.exists():
        p.unlink()
        print(f"removed {p}; the next `ak init` asks again")
    else:
        print("no profile to remove")
    return 0


def _wrap(fn):
    def run(a):
        try:
            return fn(a)
        except C.ConfigError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
    return run


def register(sub) -> None:
    p = sub.add_parser("profile", help="your preferences for every project (~/.config/agentrykit/profile.toml)")
    s = p.add_subparsers(dest="profile_cmd", metavar="<action>", required=True)
    x = s.add_parser("show", help="print the profile")
    x.add_argument("--json", action="store_true")
    x.set_defaults(func=_wrap(cmd_show))
    x = s.add_parser("get", help="print one key")
    x.add_argument("key")
    x.set_defaults(func=_wrap(cmd_get))
    x = s.add_parser("set", help="set one key, e.g. report.style plain")
    x.add_argument("key")
    x.add_argument("value")
    x.set_defaults(func=_wrap(cmd_set))
    x = s.add_parser("unset", help="remove one key")
    x.add_argument("key")
    x.set_defaults(func=_wrap(cmd_unset))
    x = s.add_parser("path", help="where the profile lives")
    x.set_defaults(func=_wrap(cmd_path))
    x = s.add_parser("import", help="copy preferences from a project or a TOML file")
    g = x.add_mutually_exclusive_group(required=True)
    g.add_argument("--from-project", metavar="DIR")
    g.add_argument("--from", dest="src", metavar="F.toml")
    x.set_defaults(func=_wrap(cmd_import))
    x = s.add_parser("reset", help="delete the profile (the next `ak init` asks again)")
    x.set_defaults(func=_wrap(cmd_reset))
