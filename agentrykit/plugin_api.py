"""Plugin API 1: what a plugin's `register(api)` may hook into.

A plugin module exposes one function, `register(api: Api) -> None`. Registration has no side
effects; a hook the manifest's [hooks] table does not declare raises PluginError. The kit then uses
what was registered:

  cap bonus                    dispatch.decide (via Inputs.cap_bonus)
  usage                        capacity.usage: the login's usage windows (first link of the chain)
  duties                       the watcher spawns `ak plugin run-duty <name> <duty>` (a subprocess)
  command                      `ak <name> ...` (cli.py, only when plugins.json exists)
  config schema                validated per-user plugin config; invalid = that plugin's hooks off
  doctor                       a "plugins" section in `ak doctor`

`Context` is the only kit surface a plugin should use; it is the compatibility promise of API 1.
Installing, the registry, the hash check, import and `Api` live in `agentrykit.plugins` (A1);
this module validates each plugin's config and wires what was registered into the kit.
"""
from __future__ import annotations

import copy
import datetime as _dt
import json
import os
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Mapping

from agentrykit import util
from agentrykit.capacity import Usage, Window  # noqa: F401 - re-exported for plugins (usage hook)
from agentrykit.plugins import PLUGIN_API, Api, PluginError  # noqa: F401 - re-exported for plugins

DUTY_TIMEOUT_MAX = 300
DUTY_LOG_MAX = 1 << 20
DUTY_FAIL_ALERT = 3
HOOK_TIMEOUT_SEC = 2.0


# ---------------------------------------------------------------- data the hooks see and return
@dataclass(frozen=True)
class CapBonus:
    max_chats: int = 0
    roles: Mapping[str, int] = field(default_factory=dict)
    reason: str = ""


@dataclass(frozen=True)
class DispatchView:
    cfg: Mapping
    queued: tuple[dict, ...]
    running: tuple[Any, ...]
    limited: Mapping[str, str]
    now: _dt.datetime
    state_dir: Path


@dataclass
class Check:
    status: str                        # ok | warn | fail | info
    name: str
    detail: str
    fix: str = ""


def __getattr__(name: str):
    """The classes the logins add-on brings for its plugin hooks (logins.plugin_names)."""
    from agentrykit import logins
    got = None if name.startswith("_") else logins.get().plugin_names().get(name)
    if got is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return got


# ---------------------------------------------------------------- registration
def registered(api: Api) -> list[str]:
    """The hooks a plugin actually registered (for doctor)."""
    out = [k for k, v in (*api.extra.items(), ("cap_bonus", api.cap_bonus_fn), ("usage", getattr(api, "usage_fn", None)), ("command", api.command_build),
                          ("config", api.schema), ("doctor", api.doctor_fn)) if v is not None]
    out += [f"panel:{t}" for t, _, _ in getattr(api, "panels", [])]
    return out + [f"duty:{d}" for d in api.duties]


@dataclass
class Loaded:
    """What the loader hands the kit: the plugins that are ON for this project, and why others are off."""
    apis: dict[str, Api] = field(default_factory=dict)
    cfgs: dict[str, dict] = field(default_factory=dict)       # validated plugin config (defaults filled)
    off: dict[str, str] = field(default_factory=dict)         # name -> reason
    entries: dict[str, dict] = field(default_factory=dict)    # registry entries enabled for this project

    def hooked(self, hook: str) -> list[str]:
        """The plugins that registered this hook of the logins add-on."""
        return [n for n, a in self.apis.items() if a.extra.get(hook)]

    def bonuses(self) -> list[str]:
        return [n for n, a in self.apis.items() if a.cap_bonus_fn]


# ---------------------------------------------------------------- paths + registry (read side)
def plugins_disabled() -> bool:
    from agentrykit import plugins as P
    return P.disabled_by_env()


def registry_path() -> Path:
    return util.plugins_registry_path()


def plugin_config_path(name: str) -> Path:
    return util.plugin_config_path(name)


def plugin_state_dir(root: Path, name: str) -> Path:
    return util.plugin_state_dir(root, name)


def project_id(root: Path) -> str:
    return util.project_id(root)


# ---------------------------------------------------------------- config
def validate_config(schema: Mapping, tree: Mapping, cross: Callable | None = None) -> tuple[list[str], list[str]]:
    """Check a plugin's config tree against its flat schema of config.Field (dotted keys allowed)."""
    from agentrykit import config as C
    errors, warnings = [], []
    known = set(schema)
    for key in _flat_keys(tree, schema):
        if key not in known:
            warnings.append(f"unknown key {key}")
    for key, f in schema.items():
        try:
            v = C._get_in(dict(tree), key)
        except KeyError:
            continue
        errors += _check_field(key, f, v)
    if cross and not errors:
        try:
            e2, w2 = cross(copy.deepcopy(dict(tree)))
            errors += list(e2)
            warnings += list(w2)
        except Exception as e:  # a plugin bug is a config error, never a crash
            errors.append(f"validate() raised {type(e).__name__}: {e}")
    return errors, warnings


def _check_field(key: str, f, v) -> list[str]:
    from agentrykit import config as C
    if f.type != "tables":
        return C._check(key, f, v)
    if not isinstance(v, list) or not all(isinstance(x, dict) for x in v):
        return [f"{key}: expected an array of tables ([[{key}]])"]
    errs = []
    item = getattr(f, "item", None) or {}
    for i, row in enumerate(v):
        for k in row:
            if k not in item:
                errs.append(f"{key}[{i}]: unknown key {k}")
        for k, sub in item.items():
            if k in row:
                errs += _check_field(f"{key}[{i}].{k}", sub, row[k])
    return errs


def _flat_keys(tree: Mapping, schema: Mapping, prefix: str = "") -> list[str]:
    out = []
    for k, v in tree.items():
        key = f"{prefix}{k}"
        if isinstance(v, dict) and key not in schema:
            out += _flat_keys(v, schema, key + ".")
        else:
            out.append(key)
    return out


def config_with_defaults(schema: Mapping, tree: Mapping) -> dict:
    from agentrykit import config as C
    out = copy.deepcopy(dict(tree))
    for key, f in schema.items():
        try:
            C._get_in(out, key)
        except KeyError:
            C._set_in(out, key, copy.deepcopy(f.default))
    return out


def validate_enabled(root: Path) -> tuple[list[str], list[str]]:
    """`ak config validate`: every enabled plugin's config file, messages prefixed `plugin <name>:`."""
    if plugins_disabled() or not registry_path().is_file():
        return [], []
    lp = loaded(root, refresh=True)
    errs, warns = [], []
    for name, why in lp.off.items():
        if why.startswith("config"):
            errs.append(f"plugin {name}: {why}")
    for name, api in lp.apis.items():
        if api.schema is None:
            continue
        e, w = validate_config(api.schema, read_plugin_config(name), api.validate)
        errs += [f"plugin {name}: {x}" for x in e]
        warns += [f"plugin {name}: {x}" for x in w]
    return errs, warns


def read_plugin_config(name: str) -> dict:
    from agentrykit import plugins as P
    return P.read_plugin_config(name)


def apply_config(api: Api) -> tuple[dict | None, str]:
    """(config, "") when valid (or no schema), (None, reason) when the plugin must stay off."""
    try:
        tree = read_plugin_config(api.name)
    except Exception as e:
        return None, f"config unreadable: {e}"
    if api.schema is None:
        return tree, ""
    errs, _ = validate_config(api.schema, tree, api.validate)
    if errs:
        return None, "config invalid: " + "; ".join(errs[:3])
    return config_with_defaults(api.schema, tree), ""


# ---------------------------------------------------------------- loading
_CACHE: dict[str, Loaded] = {}
_SAID: set[str] = set()


def loaded(root: Path, refresh: bool = False) -> Loaded:
    """The enabled plugins for this project with valid config, cached per process. Never raises."""
    if plugins_disabled() or not registry_path().is_file():
        return Loaded()
    key = str(Path(root).resolve())
    if key in _CACHE and not refresh:
        return _CACHE[key]
    from agentrykit import plugins as P
    res = Loaded()
    try:
        if refresh:
            P._CACHE.pop(util.project_id(root), None)
        base = P.load_plugins(root, quiet=True)
        res.off.update(base.off)
        res.entries = {e["name"]: e for e in P.enabled_entries(root)}
        for name, lp in base.plugins.items():
            cfg, why = apply_config(lp.api)
            if cfg is None:
                res.off[name] = why
            else:
                res.apis[name], res.cfgs[name] = lp.api, cfg
    except Exception as e:
        res = Loaded(off={"*": f"loader failed: {type(e).__name__}: {e}"})
    for n, why in res.off.items():
        if n not in _SAID:
            _SAID.add(n)
            print(f"ak: plugin {n} is off: {why}", file=sys.stderr)
    _CACHE[key] = res
    return res


def clear_cache() -> None:
    from agentrykit import plugins as P
    _CACHE.clear()
    _SAID.clear()
    P.reset_cache()


# ---------------------------------------------------------------- Context
class Context:
    def __init__(self, root: Path, name: str, cfg: Mapping, plugin_cfg: Mapping, now: _dt.datetime | None = None):
        self.root = Path(root)
        self.name = name
        self.project_id = project_id(self.root)
        self.now = now or _dt.datetime.now().astimezone()
        self.cfg = MappingProxyType(copy.deepcopy(dict(cfg)))
        self.plugin_cfg = MappingProxyType(copy.deepcopy(dict(plugin_cfg)))
        self.state_dir = plugin_state_dir(self.root, name)

    def _kit_state(self) -> Path:
        from agentrykit import board as B
        return B.kit_state_dir(self.root)

    def __getattr__(self, name: str):
        """What the logins add-on gives plugins (logins.plugin_context), as a method."""
        from agentrykit import logins
        fn = None if name.startswith("_") else logins.get().plugin_context.get(name)
        if fn is None:
            raise AttributeError(f"Context has no {name!r}")
        return lambda *a, **k: fn(self, *a, **k)

    def running(self) -> list:
        from agentrykit import dispatch as D, launch as L
        return [D.Running(w["ticket"], w["role"], w.get("account", ""), w["pane"])
                for w in L.running_workers(dict(self.cfg))]

    def limited(self) -> dict[str, str]:
        from agentrykit import dispatch as D
        return D.load_limited(self._kit_state())

    def mark_limited(self, account: str, until_iso: str | None, reason: str = "") -> None:
        from agentrykit import dispatch as D
        D.mark_limited(self._kit_state(), account, until_iso)
        self.log_event("mark_limited", account=account, until=until_iso or "", reason=reason)

    def requeue(self, ticket_id: str, note: str) -> None:
        from agentrykit import board as B
        B.Board(self._kit_state()).requeue(ticket_id, note, by=f"plugin {self.name}")

    def retire_chat(self, pane: str, reason: str) -> None:
        from agentrykit import launch as L
        L.retire_pane(dict(self.cfg), pane, reason)
        self.log_event("retire_chat", pane=pane, reason=reason)

    def alert(self, what: str, detail: str = "") -> None:
        alert(self.root, self.name, what, detail)

    def log_event(self, kind: str, **fields) -> None:
        from agentrykit._ccommon import log_event
        log_event(self.root, f"plugin.{self.name}.{kind}", **fields)

    def run(self, argv: list[str], timeout: float) -> subprocess.CompletedProcess:
        if not isinstance(argv, (list, tuple)) or not all(isinstance(a, str) for a in argv):
            raise PluginError("ctx.run takes an argv list of strings, never a shell string")
        return util.run(list(argv), cwd=self.root, timeout=timeout)


def alert(root: Path, plugin: str, what: str, detail: str = "") -> None:
    """A watch.alert: an event the watcher turns into a line for the lead."""
    from agentrykit._ccommon import log_event
    log_event(Path(root), "watch.alert", plugin=plugin, what=what, detail=detail)


def context(root: Path, name: str, cfg: Mapping | None = None, lp: Loaded | None = None) -> Context:
    if cfg is None:
        from agentrykit import board as B
        cfg = B.kit_config(Path(root))
    lp = lp or loaded(root)
    return Context(root, name, cfg, lp.cfgs.get(name, {}))


# ---------------------------------------------------------------- dispatch hooks
def call_hook(fn: Callable, req: Any, timeout: float = HOOK_TIMEOUT_SEC) -> tuple[str, Any]:
    """Run a plugin's hook with a time limit. Returns ("ok", result) | ("error", text) | ("timeout", "")."""
    box: dict = {}

    def go():
        try:
            box["r"] = fn(req)
        except BaseException as e:  # noqa: BLE001 - a plugin's sys.exit must not end dispatch either
            box["e"] = f"{type(e).__name__}: {e}"
    t = threading.Thread(target=go, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        return "timeout", ""
    if "e" in box:
        return "error", box["e"]
    return "ok", box.get("r")


def clamp_bonus(b: CapBonus | None, cfg: Mapping) -> CapBonus | None:
    """limits.plugin_cap_bonus_max caps the global and every per-role bonus (0 = no bonus at all)."""
    if b is None:
        return None
    mx = int((cfg.get("limits") or {}).get("plugin_cap_bonus_max", 0) or 0)
    if mx <= 0:
        return None
    clip = lambda n: max(0, min(int(n or 0), mx))  # noqa: E731
    return CapBonus(clip(b.max_chats), {r: clip(n) for r, n in dict(b.roles or {}).items()}, b.reason)


def bonus_hook(root: Path, inp) -> CapBonus | None:
    """The one enabled plugin's cap bonus for dispatch.gather. Two of them = neither used."""
    lp = loaded(root)
    bn = lp.bonuses()
    if len(bn) != 1:
        return None
    view = DispatchView(MappingProxyType(dict(inp.cfg)), tuple(inp.queued), tuple(inp.running),
                        MappingProxyType(dict(inp.limited)), inp.now or _dt.datetime.now().astimezone(),
                        plugin_state_dir(root, bn[0]))
    st, res = call_hook(lp.apis[bn[0]].cap_bonus_fn, view)
    if st == "ok" and isinstance(res, CapBonus):
        return res
    if st != "ok":
        alert_hourly(root, bn[0], "cap_bonus", f"cap bonus {st}: {res}")
    return None


def usage_hook(root: Path, now: _dt.datetime | None = None) -> Usage | None:
    """The one enabled plugin's usage(ctx) answer; two usage plugins = neither; failures alert hourly."""
    if plugins_disabled() or not registry_path().is_file():
        return None
    lp = loaded(root)
    names = [n for n, a in lp.apis.items() if getattr(a, "usage_fn", None)]
    if len(names) != 1:
        return None
    name = names[0]
    ctx = context(root, name, lp=lp)
    if now is not None:
        ctx.now = now
    st, res = call_hook(lp.apis[name].usage_fn, ctx)
    if st == "ok":
        return res if isinstance(res, Usage) else None
    alert_hourly(root, name, "usage", f"usage {st}: {res}")
    return None


def alert_hourly(root: Path, plugin: str, key: str, detail: str, now: _dt.datetime | None = None) -> bool:
    """At most one alert per plugin+key per hour (hook failures happen every dispatch pass)."""
    now = now or _dt.datetime.now().astimezone()
    f = plugin_state_dir(root, plugin) / "alerts.json"
    try:
        seen = json.loads(f.read_text())
    except (OSError, ValueError):
        seen = {}
    last = seen.get(key)
    if last and (now - _dt.datetime.fromisoformat(last)).total_seconds() < 3600:
        return False
    seen[key] = now.isoformat(timespec="seconds")
    util.atomic_write(f, json.dumps(seen))
    alert(root, plugin, key, detail)
    return True


# ---------------------------------------------------------------- duties
def _duty_state(root: Path, name: str) -> Path:
    return plugin_state_dir(root, name) / "duties.json"


def _read_json(p: Path) -> dict:
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return {}


def due_duties(root: Path, now: _dt.datetime, lp: Loaded | None = None) -> list[tuple[str, str, int]]:
    """[(plugin, duty, every_sec)] whose last start is at least every_sec ago (or never)."""
    lp = lp or loaded(root)
    out = []
    for name, api in lp.apis.items():
        st = _read_json(_duty_state(root, name))
        for duty, (every, _fn) in api.duties.items():
            last = (st.get(duty) or {}).get("last_start")
            if not last or (now - _dt.datetime.fromisoformat(last)).total_seconds() >= every:
                out.append((name, duty, every))
    return out


def _record(root: Path, name: str, duty: str, **kv) -> dict:
    f = _duty_state(root, name)
    with util.file_lock(f.with_suffix(".lock")):
        st = _read_json(f)
        d = st.setdefault(duty, {})
        d.update(kv)
        util.atomic_write(f, json.dumps(st, indent=1, sort_keys=True))
    return d


def _rotate(log: Path) -> None:
    try:
        if log.stat().st_size > DUTY_LOG_MAX:
            os.replace(log, log.with_suffix(".log.1"))
    except OSError:
        pass


def spawn_duty(root: Path, name: str, duty: str, every: int, now: _dt.datetime | None = None,
               python: str | None = None) -> int:
    """Run one duty as `python -m agentrykit plugin run-duty`; returns its exit code (124 = killed at timeout).

    last_start is written BEFORE the run so a crashing duty does not hot-loop. Three failures in a row
    -> one watch.alert; the duty keeps its schedule."""
    now = now or _dt.datetime.now().astimezone()
    _record(root, name, duty, last_start=now.isoformat(timespec="seconds"))
    sd = plugin_state_dir(root, name)
    log = sd / f"duty-{duty}.log"
    _rotate(log)
    kit = str(Path(__file__).resolve().parent.parent)
    env = dict(os.environ, AGENTRYKIT_ROOT=str(root),
               PYTHONPATH=kit + (os.pathsep + os.environ["PYTHONPATH"] if os.environ.get("PYTHONPATH") else ""))
    timeout = min(every, DUTY_TIMEOUT_MAX)
    with open(log, "a") as fh:
        fh.write(f"--- {now.isoformat(timespec='seconds')} {duty}\n")
        fh.flush()
        try:
            p = subprocess.Popen([python or sys.executable, "-m", "agentrykit", "plugin", "run-duty", name, duty],
                                 cwd=root, env=env, stdout=fh, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                 start_new_session=True)
            try:
                rc = p.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                os.killpg(p.pid, 9)
                p.wait()
                rc = 124
                fh.write(f"killed after {timeout}s\n")
        except OSError as e:
            fh.write(f"could not start: {e}\n")
            rc = 127
    st = _read_json(_duty_state(root, name)).get(duty, {})
    fails = 0 if rc in (0, 75) else int(st.get("fails", 0)) + 1
    _record(root, name, duty, last_rc=rc, fails=fails)
    if fails == DUTY_FAIL_ALERT:
        alert(root, name, f"duty {duty}", f"failed {fails} times in a row (last exit {rc}); log: {log}")
    return rc


def run_due(root: Path, cfg: Mapping, now: _dt.datetime | None = None) -> list[tuple[str, str, int]]:
    """The watcher's duty step. `watch.plugin_duties = false` turns it off."""
    if (cfg.get("watch") or {}).get("plugin_duties", True) is False:
        return []
    now = now or _dt.datetime.now().astimezone()
    ran = []
    for name, duty, every in due_duties(root, now):
        ran.append((name, duty, spawn_duty(root, name, duty, every, now)))
    return ran


def run_duty_here(root: Path, name: str, duty: str) -> int:
    """`ak plugin run-duty`: run one duty in THIS process under its lock. 75 = already running."""
    lp = loaded(root)
    api = lp.apis.get(name)
    if api is None:
        print(f"plugin {name} is not on here: {lp.off.get(name, 'not installed or not enabled for this project')}",
              file=sys.stderr)
        return 2
    if duty not in api.duties:
        print(f"plugin {name} has no duty {duty!r} (has: {', '.join(api.duties) or 'none'})", file=sys.stderr)
        return 2
    lock = plugin_state_dir(root, name) / f"duty-{duty}.lock"
    try:
        with util.file_lock(lock, timeout=0):
            api.duties[duty][1](context(root, name, lp=lp))
    except util.LockTimeout:
        print(f"duty {name}/{duty} is already running", file=sys.stderr)
        return 75
    return 0


# ---------------------------------------------------------------- cockpit panels
@dataclass(frozen=True)
class Panel:
    plugin: str
    title: str
    render: Callable
    actions: Mapping[str, tuple]


def panels(root: Path) -> list[Panel]:
    """Every panel the project's enabled plugins registered, in plugin order. Never raises."""
    if plugins_disabled() or not registry_path().is_file():
        return []
    lp = loaded(root)
    return [Panel(name, t, fn, dict(acts)) for name, api in lp.apis.items()
            for t, fn, acts in getattr(api, "panels", [])]


def panel_lines(root: Path, p: Panel, width: int, height: int) -> list[str]:
    """The panel's lines, clipped; a plugin failure is one line, never a crash of the board."""
    try:
        lines = [str(x) for x in p.render(context(root, p.plugin), width, height)]
    except Exception as e:  # noqa: BLE001 - a plugin must never take the board down
        lines = [f"{p.plugin}: panel failed: {type(e).__name__}: {e}"]
    return [x[:width] for x in lines][:height]


def panel_action(root: Path, p: Panel, key: str) -> str:
    """Run one action of the panel (the caller has a normal terminal). Returns its one-line result."""
    act = p.actions.get(key)
    if act is None:
        return ""
    try:
        return str(act[1](context(root, p.plugin)) or "done")
    except Exception as e:  # noqa: BLE001
        return f"{act[0]}: failed: {type(e).__name__}: {e}"


# ---------------------------------------------------------------- CLI commands
def add_commands(sub, root: Path | None) -> list[str]:
    """Add `ak <plugin>` for each enabled plugin with a command. Names already taken are refused."""
    if root is None or plugins_disabled() or not registry_path().is_file():
        return []
    lp = loaded(root)
    added = []
    for name, api in lp.apis.items():
        if not api.command_build:
            continue
        if name in sub.choices:
            lp.off.setdefault(name + ":command", f"command {name!r} would shadow a built-in command")
            continue
        p = sub.add_parser(name, help=f"(plugin) {lp.entries.get(name, {}).get('summary', '') or name}")
        try:
            api.command_build(p)
        except Exception as e:
            print(f"ak: plugin {name}: command setup failed: {type(e).__name__}: {e}", file=sys.stderr)
            sub._name_parser_map.pop(name, None)
            continue
        p.set_defaults(func=_handler_for(root, name), _plugin_parser=p)
        added.append(name)
    return added


def _handler_for(root: Path, name: str) -> Callable:
    def run(args) -> int:
        h = getattr(args, "handler", None)
        if h is None:
            args._plugin_parser.print_help()
            return 0
        return int(h(args, context(root, name)) or 0)
    return run


# ---------------------------------------------------------------- doctor
def doctor_checks(root: Path, cfg: Mapping) -> list[Check]:
    """The "plugins" section of `ak doctor` (built-in checks, then each plugin's own)."""
    if plugins_disabled() or not registry_path().is_file():
        return []
    lp = loaded(root, refresh=True)
    out: list[Check] = []
    for name, why in lp.off.items():
        out.append(Check("fail", f"plugin:{name}", f"off: {why}",
                         "review it and `ak plugin add` again" if "changed" in why else "ak plugin show " + name))
    for name, api in lp.apis.items():
        e = lp.entries.get(name, {})
        out.append(Check("ok", f"plugin:{name}", f"{e.get('version', '?')} on: {', '.join(registered(api)) or 'no hooks'}"))
        if e.get("linked"):
            out.append(Check("warn", f"plugin:{name}", "linked (development install): its code can change without review"))
        p = plugin_config_path(name)
        if p.exists() and p.stat().st_mode & 0o077:
            out.append(Check("warn", f"plugin:{name}", f"{p} is readable by others", f"chmod 600 {p}"))
    from agentrykit import logins
    more = [(h.replace("_", " "), lp.hooked(h)) for h in logins.get().plugin_hooks]
    for kind, names in (*more, ("cap bonus", lp.bonuses())):
        if len(names) > 1:
            out.append(Check("fail", "plugins", f"{len(names)} plugins register an {kind} ({', '.join(names)}); none is used",
                             "disable all but one for this project"))
    bonus_max = int((cfg.get("limits") or {}).get("plugin_cap_bonus_max", 0) or 0)
    if lp.bonuses() and bonus_max == 0:
        out.append(Check("info", "plugins", "a cap bonus is registered but limits.plugin_cap_bonus_max is 0, so it adds nothing"))
    for name, api in lp.apis.items():
        if not api.doctor_fn:
            continue
        try:
            for c in api.doctor_fn(context(root, name, cfg, lp)) or []:
                out.append(Check(c.status if c.status in ("ok", "warn", "fail", "info") else "warn",
                                 f"plugin:{name} {c.name}", c.detail, getattr(c, "fix", "")))
        except Exception as ex:
            out.append(Check("warn", f"plugin:{name}", f"its doctor check raised {type(ex).__name__}"))
    return out


# ---------------------------------------------------------------- `ak plugin run-duty`
def add_run_duty(plugin_subparsers) -> None:
    """A1's `ak plugin` parser calls this so `ak plugin run-duty <name> <duty>` exists."""
    r = plugin_subparsers.add_parser("run-duty", help="internal: run one plugin duty now (what the watcher spawns)")
    r.add_argument("name")
    r.add_argument("duty")
    r.set_defaults(func=_cmd_run_duty)


def _cmd_run_duty(a) -> int:
    root = util.find_project_root() or Path(os.environ.get("AGENTRYKIT_ROOT") or Path.cwd())
    return run_duty_here(root, a.name, a.duty)
