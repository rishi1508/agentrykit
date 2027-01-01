"""Settings, from inside AgentryKit: the cockpit's settings screen (press s on the board pane) and the
top chat's guide (the assistant, or the lead).

    ak settings            # the menu screen: arrow keys + Enter, every field with its value and a hint
    ak settings            # outside a project: the Home section (machine-wide, projects.toml [home])
    ak settings guide      # what the top chat runs for plain requests ("turn off growth", "allow 3 developers")

Both call the same code as the CLI: config.set_key/unset_key (`ak config set|unset`), roles.enable_role/
disable_role/new_role/add_preference (`ak roles ...`) and, for the editor/reset/diff, `ak roles` itself.
Changes are saved at once; dispatch and the watcher re-read the config on their next tick (about a minute).
The model (Settings) has no curses in it so it can be tested; the screen is stdlib curses only.
"""
from __future__ import annotations

import argparse
import contextlib
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import config as C
from . import logins
from . import registry as G
from . import roles as R
from . import term
from . import util

HINT = "Change anything: ak settings, or just ask your Assistant (or Manager)."   # bare `ak` in a shell

def role_label(name: str) -> str:
    """A role as people say it: the kit's "lead" is the team's Manager."""
    return "Manager" if name == "lead" else name.capitalize()


_LOGIN = logins.get().settings_page[0]        # the section about the Claude login and its usage
SECTIONS = [
    ("roles", "Roles", "Turn roles on or off, or make a new one"),
    ("instructions", "Role instructions", "What each role is told: add a preference, edit, reset, diff"),
    ("models", "Models and effort", "Default model and effort, and each role's own"),
    ("caps", "Caps", "Ceilings on chats, heavy jobs and sub-agents; usage pacing and memory decide how many run"),
    ("gate", "Gate command", "Commands the kit runs; the gate must pass before a merge lands"),
    ("team", "Team and schedule", f"Start or stop the team, digest window, quiet hours, {logins.get().team_page}web page"),
    logins.get().settings_page,
    ("budget", "Budget", "Token budget, checked by ak doctor"),
    ("watchdogs", "Watchdogs", "Memory, disk, runaway test browsers, site watch, crash recovery, idle work, usage"),
    ("other", "Everything else", "Approvals, top chat, schedule, launch, guard, merge, watch and the rest"),
    ("plugins", "Plugins", "Each plugin's own settings and commands"),
    ("project", "This project", "Rename it, its priority among your projects, and pause"),
    ("home", "Home (all projects)", "Main assistant's name, machine-wide chats, pace, web page, idle close"),
]
HOME_SECTIONS = [s for s in SECTIONS if s[0] == "home"]
# Shown in Team and schedule (not Everything else): what a person looks for when they think "when am I told".
TEAM_KEYS = ("lead.digest_minutes", "schedule.quiet_hours")
_LABELS = {"lead.digest_minutes": "Digest window (minutes)", "schedule.quiet_hours": "Quiet hours"}
PAUSED_UNTIL = "9999-01-01T00:00:00+00:00"     # a login paused by hand: "limited" until the owner resumes it
# Item keys outside the project config: "home.<k>" = projects.toml [home], "registry.<k>" = this project's row.
_PROJECT_KEYS = {"priority": "Order among your projects when slots are shared (first: before all others; high 3 : normal 2 : low 1)",
                 "paused": "true = no new worker chats for this project; it stays listed"}
_PREFIX = {"models": ("models.",), "caps": ("limits.",), "gate": ("commands.",), _LOGIN: ("claude.", "usage.", "dispatch.", *logins.get().settings_keys),
           "budget": ("budget.",), "watchdogs": ("watchdogs.",)}
_ROLE_KEYS = {"models": ("model", "effort"), "caps": ("cap",)}

LEAD_GUIDE = """\
Change the setup when {owner} asks in plain words. Run the command; never edit .agentrykit files by hand.
Then confirm in one line ("Done: growth is off."). Not sure what they mean? Ask one short question.

  show my settings             ak config show            (one value: ak config get limits.max_chats)
  what can I change            ak config keys            (roles: ak roles list)
  add a QA role                ak roles enable qa
  turn off growth              ak roles disable growth   (say if it lists open tickets)
  a new role "docs"            ak roles new docs --from developer
  make the reviewer stricter   ak roles edit reviewer --add "Request changes when a path has no test"
                               (all projects: add --user; every role: ak roles edit all --add "...")
  what did I change / undo it  ak roles diff reviewer / ak roles reset reviewer
  use sonnet for docs tickets  ak roles set docs model sonnet   (one ticket: ak board add ... --model sonnet)
  allow 3 developers           ak roles set developer cap 3     (all chats: ak config set limits.max_chats 16)
  more effort for the reviewer ak roles set reviewer effort high
  default model / effort       ak config set models.default sonnet / ak config set models.effort high
  gate command                 ak config set commands.gate "npm test"
  {login}
  budget                       ak config set budget.pace_target_pct 70
  back to the default          ak config unset <key>

A refused value prints why: tell {owner} in one line, don't work around it.
Approvals, guard, deploy/release commands, merge.push and plugins are {owner}'s own: the guard blocks
them for you. Tell {owner}: "press s in the cockpit, or run ak config set <key> <value>".
"""

# Keys that loosen the guard or reach outside the repo: the human changes them, never a chat.
HUMAN_KEYS = ("approvals.", "guard.", "kit.addon", "launch.mode47", "launch.permission_mode", "launch.sandbox", "launch.sandbox_domains", "commands.deploy", "commands.release",
              "merge.push", "merge.remote", "merge.mode", "merge.auto_accept_remote")


# Written by the kit itself (init, migrate): shown by `ak config show`, never offered for editing here.
INTERNAL_KEYS = ("kit.", "system.", "commands.gate_verified")
TITLE = "AgentryKit settings: saved at once, in use within a minute"


def internal(key: str) -> bool:
    return any(key == k or (k.endswith(".") and key.startswith(k)) for k in INTERNAL_KEYS)


def label_for(key: str) -> str:
    """Words for a config key: limits.max_chats -> Max chats, roles.qa.cap -> qa: cap, approvals.push -> Approvals: push."""
    if key in _LABELS:
        return _LABELS[key]
    parts = key.split(".")
    tail = parts[-1].replace("_", " ")
    if parts[0] == "roles" and len(parts) == 3:
        return f"{parts[1]}: {tail}"
    if any(key.startswith(p) for ps in _PREFIX.values() for p in ps):
        return tail[:1].upper() + tail[1:]
    return f"{parts[0].replace('_', ' ').capitalize()}: {tail}"


def row_value(it: "Item") -> str:
    """The value as the list shows it: a value nobody set says so."""
    return it.value + ("  (default)" if it.unset and not it.value.startswith("(") else "")


# Of those, the ones the top chat and the lead may change too: push, tag, release, deploy,
# money, messages and data deletion stay the owner's (their own copy of approvals decides those anyway).
TOP_CHAT_KEYS = ("approvals.settings", "guard.")
TOP_CHAT_ROLES = ("assistant", "lead")


def _match(key: str, keys) -> bool:
    return any(key == k or (k.endswith(".") and key.startswith(k)) for k in keys)


def human_only(key: str, role: str | None = None, root=None) -> bool:
    """Is `key` the owner's alone? `role`: the chat asking; the top chat and the lead may change TOP_CHAT_KEYS,
    and in 47 mode (no blocker at all for the top chat) every key; launch.mode47=true is refused by
    value where it is set (config.set_key, profile.set_key: owner.mode47_on_refusal)."""
    if role in TOP_CHAT_ROLES and _match(key, TOP_CHAT_KEYS):
        return False
    if role in TOP_CHAT_ROLES:
        from agentrykit import owner
        if owner.in_47(root) and owner.top_chat_role():
            return False
    return _match(key, HUMAN_KEYS)


@dataclass
class Item:
    kind: str          # field | role | new-role | instructions
    key: str           # config key (field), role name (role, instructions)
    label: str
    value: str
    hint: str
    choices: tuple = ()   # pick-list for field; empty = type a value
    typed: bool = True    # a pick-list may also take a typed value
    default: str = ""     # field: the built-in default, as text
    unset: bool = False   # field: not in the config file, so the default is in use


def _fmt(v) -> str:
    if isinstance(v, str):
        return v if v != "" else '""'
    return C.toml_value(v)


class Settings:
    """Reads the config fresh on every call, so the screen always shows what is on disk."""

    def __init__(self, root: Path | None):
        self.root = Path(root) if root else None    # None = outside any project: Home only

    # ---- reading
    def cfg(self) -> C.Config:
        return C.load(self.root, required=True)

    def _file(self) -> dict:
        """The config file as written, without defaults filled in (to tell a set value from a default)."""
        import tomllib
        try:
            return tomllib.loads(util.config_path(self.root).read_text())
        except (OSError, tomllib.TOMLDecodeError):
            return {}

    def sections(self) -> list[tuple[str, str, str]]:
        return SECTIONS if self.root else HOME_SECTIONS

    def home_items(self) -> list[Item]:
        h, out = G.home(), []
        for k, (typ, default, lo, hi, hint) in G.HOME_FIELDS.items():
            v = h.get(k, default)
            val = "(not asked yet)" if v == "" else _fmt(v) + ("" if k in h else " (default)")
            if lo is not None:
                hint += f" [{lo}-{hi}]"
            out.append(Item("home", f"home.{k}", k, val, hint))
        return out + self.home_actions()

    def project_items(self) -> list[Item]:
        if not G.is_registered(self.root):
            return [Item("register", "", "+ add to the machine registry", "not registered",
                         "Not in the machine registry yet: Enter registers it (ak projects add .)")]
        p = G.resolve(str(G._main_root(self.root)))
        return [Item("rename", "", "Rename this project", p.name,
                     "Enter: a new name, shown everywhere (tabs, bar, chat names, web page, registry); the board "
                     "and history stay (ak projects rename)"),
                Item("project", "registry.priority", "priority", p.priority, _PROJECT_KEYS["priority"],
                     G.PRIORITIES, False),
                Item("project", "registry.paused", "paused", _fmt(p.paused), _PROJECT_KEYS["paused"],
                     ("true", "false"), False)]

    def enabled(self) -> list[str]:
        return list((self.cfg().data.get("roles") or {}))

    def all_roles(self) -> list[str]:
        enabled = self.enabled()
        rdir = self.root / R.STATE_DIR / "roles"
        custom = sorted({p.stem for d in (rdir, R.user_roles_dir()) if d.is_dir() for p in d.glob("*.md")} - {R.ALL})
        names = R.shipped() + [n for n in custom if n not in R.shipped()]
        return names + sorted(set(enabled) - set(names))

    def section_keys(self, sid: str) -> list[str]:
        """Config keys shown in a section; every SCHEMA key and every enabled role's keys are in exactly one."""
        roles = self.enabled()
        if sid in _PREFIX:
            keys = [k for k in C.SCHEMA if k.startswith(_PREFIX[sid]) and not internal(k)]
            keys += [f"roles.{r}.{k}" for r in roles for k in _ROLE_KEYS.get(sid, ())]
            return keys
        if sid == "team":
            return list(TEAM_KEYS) if self.root else []
        if sid == "other":
            taken = tuple(p for ps in _PREFIX.values() for p in ps)
            keys = [k for k in C.SCHEMA if not k.startswith(taken) and not internal(k) and k not in TEAM_KEYS]
            shown = {k for ks in _ROLE_KEYS.values() for k in ks}
            return keys + [f"roles.{r}.{k}" for r in roles for k in C.ROLE_SCHEMA if k not in shown]
        return []

    def field_item(self, key: str, cfg: C.Config | None = None) -> Item:
        cfg = cfg or self.cfg()
        f = C.field_for(key)
        v = cfg.get(key, "")
        val = _fmt(v)
        parts = key.split(".")
        if parts[0] == "roles" and parts[2] in ("model", "effort") and not v:
            val = f"(default: {cfg.get('models.default' if parts[2] == 'model' else 'models.effort')})"
        choices: tuple = ()
        typed = True
        if f.type == "bool":
            choices, typed = ("true", "false"), False
        elif f.choices:
            choices, typed = tuple(f.choices), False
        elif key.endswith("model") or key.endswith("_model") or key == "models.default":
            choices = (("",) if parts[0] == "roles" else ()) + C.MODEL_ALIASES
        node = self._file()
        for part in parts:
            node = node.get(part) if isinstance(node, dict) else None
        unset = node is None
        default = "none" if f.default in ("", [], {}, None) else _fmt(f.default)
        hint = f.help + (" (only you can change this; the guard blocks chats)" if human_only(key) else "")
        hint += ("" if unset else f" · default {default}") + f" · {key}"
        return Item("field", key, label_for(key), val, hint, choices, typed, default, unset)

    def items(self, sid: str) -> list[Item]:
        if sid == "home":
            return self.home_items()
        if sid == "project":
            return self.project_items()
        if sid == "team":
            return self.team_items()
        if sid == _LOGIN:
            return [self.field_item(k) for k in self.section_keys(sid)] + logins.get().settings_items(self) + self.account_items()
        if sid == "plugins":
            return self.plugin_list()
        if sid.startswith("plugin:"):
            return self.plugin_items(sid[7:])
        if sid.startswith("account:"):
            return self.account_actions(sid[8:])
        if sid == "roles":
            on = set(self.enabled())
            out = [Item("role", n, n, "on" if n in on else "off",
                        R.DEFAULTS.get(n, {}).get("summary", "project role") + " (Enter: turn " +
                        ("off)" if n in on else "on)"), ("on", "off"), False) for n in self.all_roles()]
            return out + [Item("new-role", "", "+ new custom role", "", "Starts from another role's current text")]
        if sid == "instructions":
            # only the roles this project uses, by the names the team uses ("Manager", not "lead"),
            # and "default" for the kit's own text; the rest wait under "Add a role…"
            out = []
            for n in self.enabled() or self.all_roles():
                lay = {x["layer"].split(" ")[0] for x in R.layers(self.root, n) if x["layer"] != "shipped"}
                where = [w for k, w in (("project", "this project"), ("user", "all projects")) if k in lay]
                out.append(Item("instructions", n, role_label(n),
                                "default + your additions (" + " / ".join(where) + ")" if where else "default",
                                "Enter: add a preference, edit, reset or compare with the default"))
            rest = [n for n in self.all_roles() if n not in self.enabled()]
            if rest and self.enabled():
                out.append(Item("roles-link", "", "Add a role…", ", ".join(role_label(n) for n in rest),
                                "Turn on another role (Roles)"))
            return out
        cfg = self.cfg()
        return [self.field_item(k, cfg) for k in self.section_keys(sid)]

    # ---- team and schedule: start/stop, the windows, the web page
    def team_items(self) -> list[Item]:
        out: list[Item] = []
        if self.root:
            from agentrykit import stop as ST
            paused = ST.is_paused(self.root)
            out += [Item("action", "team.start", "Start the team", "stopped" if paused else "",
                         "Allows new chats again if stopped, then starts the watcher and queued work (ak resume + ak up)"),
                    Item("action", "team.stop", "Stop the team", "",
                         "Closes the cockpit (this screen too), the watcher and every worker; nothing new starts (ak stop)"),
                    Item("action", "team.status", "Team status", "", "What runs now (ak status)")]
            cfg = self.cfg()
            out += [self.field_item(k, cfg) for k in TEAM_KEYS]
            out += logins.get().team_items(self)
        return out + [self.web_item()]

    def web_item(self) -> Item:
        from agentrykit import web as W
        return Item("action", "web.open", "Open the web page", "running" if W.running() else "not running",
                    "Starts the local page if needed and opens it in your browser (ak home web --open)")

    def home_actions(self) -> list[Item]:
        return [self.web_item(),
                Item("action", "home.up", "Start Home (all projects)", "",
                     "The main assistant, the machine ticker and the web page (ak home up)"),
                Item("action", "home.down", "Stop Home", "", "Closes Home, the ticker and the web page (ak home down)")]

    def run_action(self, aid: str) -> tuple[str, str]:
        """(how, text): how = msg (one line) | view (show the text)."""
        if aid == "team.start":
            out = self.cli(["resume"]) + "\n" + self.cli(["up", "--no-attach"])
            return "view", out
        if aid == "team.stop":
            return "view", self.cli(["stop"])
        if aid == "team.status":
            return "view", self.cli(["status"])
        if aid == "home.up":
            return "view", self.cli(["home", "up", "--no-attach"])
        if aid == "home.down":
            return "view", self.cli(["home", "down"])
        if aid == "web.open":
            return "msg", self.open_web()
        raise ValueError(f"unknown action {aid}")

    def open_web(self) -> str:
        from agentrykit import web as W
        if W.is_agent():
            return "only you open the web page (a chat gets the address only: ak home web)"
        info = W.start()
        shown = W.url(info, key=False)      # the screen may sit in a pane a chat can read: no key on it
        if os.environ.get("AGENTRYKIT_NO_BROWSER"):
            return f"web page running at {shown} (no browser here: ak home web prints the full link)"
        import webbrowser
        try:
            with open(os.devnull, "w") as null, contextlib.redirect_stdout(null), contextlib.redirect_stderr(null):
                ok = webbrowser.open(W.url(info))
        except Exception:  # noqa: BLE001 - no browser: say where it is
            ok = False
        return f"opened {shown} in your browser" if ok else f"web page at {shown}; no browser found (ak home web)"

    # ---- the Claude login: status (ready / limited / resting / paused) and pause
    def _state(self) -> Path:
        from agentrykit import board as B
        return B.kit_state_dir(self.root)

    def account_dirs(self) -> list[str]:
        from agentrykit import account as A
        return A.configured(self.cfg().tree()) or [""]

    def account_status(self, d: str) -> str:
        import datetime as _dt
        from agentrykit import board as B
        from agentrykit import dispatch as D
        row = D._login_rows(self._state()).get(d, {})
        if row.get("paused"):
            return "paused"
        now = _dt.datetime.now(_dt.timezone.utc)
        until = D._until(D.load_limited(self._state()), d, now)
        if until:
            return f"limited until {term.local_hm(until.isoformat())}"
        try:
            dead = B.parse_time(row["last_death"]) if row.get("deaths") else None
        except (KeyError, ValueError):
            dead = None
        if dead and now - dead < _dt.timedelta(seconds=D.LOGIN_DEATH_EXPIRY_SEC):
            return f"resting ({row['deaths']} chat(s) died at start)"
        return "ready"

    def account_items(self) -> list[Item]:
        who = logins.get()
        return [Item("account", d, d or "current login", self.account_status(d) + who.account_note(self, d),
                     "Enter: pause or resume it" + who.account_hint(self, d) + "; paused = no new chats on it")
                for d in self.account_dirs()]

    def account_actions(self, d: str) -> list[Item]:
        st = self.account_status(d)
        out = [Item("acct-pause", d, "Resume" if st == "paused" else "Pause", st,
                    "Paused: dispatch starts nothing on it until you resume it" if st != "paused"
                    else "Chats may start on it again")]
        if st.startswith("limited"):
            out.append(Item("acct-clear", d, "Clear the limited mark", st, "It hit its limit; clear it if it has reset"))
        return out + logins.get().account_actions(self, d)

    def pause_account(self, d: str, on: bool) -> str:
        import json
        from agentrykit import dispatch as D
        state = self._state()
        if not on:
            D.mark_limited(state, d, None)
            return f"{d or 'current login'}: resumed"
        D.mark_limited(state, d, PAUSED_UNTIL)
        data = json.loads(D.limited_file(state).read_text())
        data[d]["paused"] = True
        util.atomic_write(D.limited_file(state), json.dumps(data, indent=1) + "\n")
        return f"{d or 'current login'}: paused (no new chats on it)"

    # ---- plugins: each one's own config (its schema) and its own commands
    def _plugins(self) -> dict:
        if not self.root:
            return {}
        from agentrykit import plugins as P
        return P.load_plugins(self.root, quiet=True).plugins

    def _plugin_tree(self, name: str) -> dict:
        from agentrykit import plugins as P
        return P.read_plugin_config(name)

    def _plugin_errors(self, name: str, tree: dict) -> list[str]:
        from agentrykit import plugins as P
        lp = self._plugins().get(name)
        return P.validate_plugin_config(name, tree, lp.api if lp else None)[0]

    def _plugin_write(self, name: str, tree: dict) -> None:
        from agentrykit import plugins as P
        errs = self._plugin_errors(name, tree)
        if errs:
            raise ValueError("; ".join(errs[:2]))
        P.write_plugin_config(name, tree)

    def plugin_value(self, name: str, key: str):
        from agentrykit import plugin_api as PA
        lp = self._plugins()[name]
        node = PA.config_with_defaults(lp.api.schema or {}, self._plugin_tree(name))
        for part in key.split("."):
            node = node.get(part) if isinstance(node, dict) else None
        return node

    def plugin_list(self) -> list[Item]:
        from agentrykit import plugins as P
        out = [Item("plugin", n, n, f"{sum(1 for f in (lp.api.schema or {}).values() if f.type != 'tables')} settings",
                    (lp.entry.get("summary") or "") + " (Enter: its settings and commands)")
               for n, lp in self._plugins().items()]
        if self.root:
            off = P.load_plugins(self.root, quiet=True).off
            out += [Item("plugin-off", n, n, "off", why) for n, why in off.items()]
        return out or [Item("plugin-off", "", "no plugins", "", "Plugins are added by you: ak plugin add <source>")]

    def plugin_items(self, name: str) -> list[Item]:
        lp = self._plugins()[name]
        tree = self._plugin_tree(name)
        out = []
        for k, f in (lp.api.schema or {}).items():
            if f.type == "tables":
                n = len(tree.get(k) or [])
                out.append(Item("plugin-table", f"{name}:{k}", k, f"{n} entr{'y' if n == 1 else 'ies'}",
                                f.help + logins.get().plugin_table_notes.get(k, "") +
                                f" · edit: ak plugin config {name} path"))
                continue
            v = self.plugin_value(name, k)
            node = tree
            for part in k.split("."):
                node = node.get(part) if isinstance(node, dict) else None
            choices, typed = (("true", "false"), False) if f.type == "bool" else (
                (tuple(f.choices), False) if f.choices else ((), True))
            out.append(Item("plugin-field", f"{name}:{k}", k, _fmt(v), f"{f.help} · {name} plugin",
                            choices, typed, _fmt(f.default), node is None))
        for sub, hlp, need in self.plugin_commands(name):
            out.append(Item("plugin-cmd", f"{name}:{sub}", f"Run: ak {name} {sub}", " ".join(f"<{n}>" for n in need),
                            hlp or "", (), True))
        return out

    def plugin_commands(self, name: str) -> list[tuple[str, str, list[str]]]:
        """(subcommand, help, required positional names) from the plugin's own `ak <name>` parser."""
        import argparse
        lp = self._plugins()[name]
        if not lp.api.command_build:
            return []
        parser = argparse.ArgumentParser(prog=f"ak {name}")
        try:
            lp.api.command_build(parser)
        except Exception:  # noqa: BLE001 - a plugin's parser that breaks lists no commands
            return []
        out = []
        for act in parser._actions:
            if isinstance(act, argparse._SubParsersAction):
                helps = {a.dest: a.help for a in act._choices_actions}
                for sub, sp in act.choices.items():
                    need = [a.dest for a in sp._actions if not a.option_strings and a.required
                            and not isinstance(a, argparse._SubParsersAction)]
                    out.append((sub, helps.get(sub) or "", need))
        return out

    def set_plugin(self, ref: str, text: str) -> str:
        from agentrykit import plugins as P
        name, key = ref.split(":", 1)
        tree = P.config_set(self._plugin_tree(name), key, text)
        self._plugin_write(name, tree)
        return f"{key} = {_fmt(self.plugin_value(name, key))} ({name})"

    def reset_plugin(self, ref: str) -> str:
        name, key = ref.split(":", 1)
        tree = self._plugin_tree(name)
        node, parts = tree, key.split(".")
        for part in parts[:-1]:
            node = node.get(part) if isinstance(node, dict) else None
        if not isinstance(node, dict) or parts[-1] not in node:
            return f"{key} was already the default"
        del node[parts[-1]]
        self._plugin_write(name, tree)
        return f"{key} back to its default ({name})"

    # ---- changing (each returns the one line to show)
    def set_value(self, key: str, text: str) -> str:
        if key == "project.name":       # a rename reaches every name site, not just the config
            from agentrykit import rename as RN
            did = RN.apply(self.root, text)
            return f"renamed to {text.strip()}" + (f" ({len(did)} step(s))" if did else " (already)")
        if key.startswith("home."):
            return f"{key} = {_fmt(G.set_home(key[5:], text))}"
        if key.startswith("registry."):
            return self._set_project(key[9:], text)
        v = C.set_key(self.root, key, text)
        return f"{key} = {_fmt(v)}"

    def reset(self, key: str) -> str:
        if key == "project.name":       # back to the folder name, at every name site
            return self.set_value(key, self.root.name)
        if key.startswith("home."):
            done = G.unset_home(key[5:])
        elif key.startswith("registry."):
            return self._set_project(key[9:], "normal" if key.endswith("priority") else "false")
        else:
            done = C.unset_key(self.root, key)
        return f"{key} back to its default" if done else f"{key} was already the default"

    def _set_project(self, field: str, text: str) -> str:
        where = str(G._main_root(self.root))
        if field == "priority":
            p = G.set_priority(where, text.strip())
            return f"{p.name}: priority {p.priority}"
        if text.strip() not in ("true", "false"):
            raise ValueError("paused must be true or false")
        p = G.set_paused(where, text.strip() == "true")
        return f"{p.name}: " + ("paused (no new worker chats)" if p.paused else "resumed")

    def register(self) -> str:
        p, added = G.ensure(self.root)
        return f"registered {p.name} ({p.priority})" if added else f"{p.name} is already registered"

    def rename(self, new: str) -> str:
        from agentrykit import rename as RN
        did = RN.apply(self.root, new)
        return "; ".join(did) if did else f"already called {new.strip()}"

    def toggle_role(self, name: str) -> str:
        if name in self.enabled():
            old = R.disable_role(self.root, name)
            if old is None:
                return f"{name} is not enabled"
            n = len(R.open_tickets(self.root, name))
            return f"{name} off" + (f"; {n} open ticket(s) wait until it is on again" if n else "")
        R.enable_role(self.root, name)
        return f"{name} on; dispatch picks it up on its next tick"

    def new_role(self, name: str, source: str = "developer") -> str:
        R.new_role(self.root, name.strip(), source.strip() or "developer")
        return f"made {name} from {source or 'developer'} and turned it on"

    def add_preference(self, name: str, line: str, layer: str = "project") -> str:
        p = R.add_preference(self.root, layer, name, line)
        return "already there" if p is None else f"added to {name}'s {layer} layer"

    def role_actions(self, name: str) -> list[tuple[str, str, list[str]]]:
        """(label, how, args): how = prefs (ask a line) | tty (the editor) | run (show output)."""
        return [
            ("Add a preference (this project)", "prefs", ["project"]),
            ("Add a preference (all my projects)", "prefs", ["user"]),
            ("Edit my additions (this project)", "tty", ["roles", "edit", name, "--project", "--prefs"]),
            ("Edit my additions (all my projects)", "tty", ["roles", "edit", name, "--user", "--prefs"]),
            ("Edit the whole brief (this project)", "tty", ["roles", "edit", name, "--project"]),
            ("Edit the whole brief (all my projects)", "tty", ["roles", "edit", name, "--user"]),
            ("Show the layers and settings", "run", ["roles", "show", name, "--layers"]),
            ("Compare with the default brief", "run", ["roles", "diff", name]),
            ("Reset this project's override", "run", ["roles", "reset", name, "--project"]),
            ("Reset my all-projects override", "run", ["roles", "reset", name, "--user"]),
        ]

    def cli(self, args: list[str], tty: bool = False) -> str:
        """Run `ak <args>` (the CLI itself) in the project; returns its output (tty: none, it owns the terminal)."""
        env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parent.parent)}
        cmd = [sys.executable, "-m", "agentrykit", *args]
        if tty:
            subprocess.run(cmd, cwd=self.root, env=env, check=False)
            return ""
        r = subprocess.run(cmd, cwd=self.root, env=env, capture_output=True, text=True, check=False)
        return (r.stdout + r.stderr).rstrip() or "(no output)"


# ------------------------------------------------------------------ the screen (stdlib curses)

FOOTER = "↑↓ move · Enter change · d default · ← back · q quit"


class Screen:
    def __init__(self, scr, model: Settings):
        import curses
        self.c = curses
        self.scr = scr
        self.m = model
        self.msg = ""
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        try:
            curses.use_default_colors()    # the terminal's own background, not a black box on a light theme
        except curses.error:
            pass
        scr.keypad(True)
        import locale
        self.ascii = term.needs_ascii(locale.getpreferredencoding(False))

    def put(self, y: int, x: int, text: str, attr: int = 0) -> None:
        h, w = self.scr.getmaxyx()
        if 0 <= y < h and x < w - 1:
            try:
                text = term.ascii_glyphs(text) if getattr(self, "ascii", False) else text
                self.scr.addnstr(y, x, term.clip(text, w - 1 - x), w - 1 - x, attr)
            except self.c.error:
                pass

    def choose(self, title: str, rows: list[tuple[str, str, str]], sel: int = 0,
               footer: str = FOOTER) -> tuple[str, int]:
        """rows = (label, value, hint). Returns (enter|back|quit|default, index)."""
        c, top = self.c, 0
        lw = min(max([len(r[0]) for r in rows] + [10]) + 2, 40)
        while True:
            h, w = self.scr.getmaxyx()
            body = max(h - 5, 1)
            sel = max(0, min(sel, len(rows) - 1))
            top = min(max(top, sel - body + 1), sel)
            self.scr.erase()
            self.put(0, 0, title, c.A_BOLD)
            for i, (label, value, _) in enumerate(rows[top:top + body]):
                self.put(2 + i, 0, f" {label:<{lw}}{value}", c.A_REVERSE if top + i == sel else 0)
            if rows:
                self.put(h - 3, 0, rows[sel][2], c.A_DIM)
            self.put(h - 2, 0, self.msg, c.A_BOLD)
            self.put(h - 1, 0, footer, c.A_DIM)
            self.scr.refresh()
            k = self.scr.getch()
            if k in (c.KEY_UP, ord("k")):
                sel -= 1
            elif k in (c.KEY_DOWN, ord("j")):
                sel += 1
            elif k == c.KEY_PPAGE:
                sel -= body
            elif k == c.KEY_NPAGE:
                sel += body
            elif k in (10, 13, c.KEY_ENTER, c.KEY_RIGHT, ord("l")):
                return "enter", sel
            elif k in (c.KEY_LEFT, 27, ord("h"), c.KEY_BACKSPACE, 127, 8):
                return "back", sel
            elif k == ord("q"):
                return "quit", sel
            elif k == ord("d"):
                return "default", sel
            if k != -1:
                self.msg = ""

    def ask(self, label: str, initial: str = "") -> str | None:
        """One line of text at the bottom. Enter accepts, Esc cancels."""
        c, buf = self.c, list(initial)
        try:
            c.curs_set(1)
        except c.error:
            pass
        try:
            while True:
                h, w = self.scr.getmaxyx()
                line = f"{label}: {''.join(buf)}"
                self.put(h - 2, 0, " " * (w - 1))
                self.put(h - 2, 0, line[-(w - 2):], c.A_BOLD)
                self.scr.move(h - 2, min(len(line), w - 2))
                self.scr.refresh()
                k = self.scr.get_wch()
                if k in ("\n", "\r", c.KEY_ENTER):
                    return "".join(buf)
                if k == "\x1b":
                    return None
                if k in ("\x7f", "\b", c.KEY_BACKSPACE):
                    buf = buf[:-1]
                elif k == "\x15":     # Ctrl-U clears the line
                    buf = []
                elif isinstance(k, str) and k.isprintable():
                    buf.append(k)
        finally:
            try:
                c.curs_set(0)
            except c.error:
                pass

    def view(self, title: str, text: str) -> None:
        lines = text.splitlines() or [""]
        self.choose(title, [(ln, "", "") for ln in lines], footer="↑↓ scroll · ← back")

    def run(self, start: str = "") -> None:
        secs = self.m.sections()
        if len(secs) == 1:      # outside a project: straight into Home
            self.section(secs[0][0], f"{TITLE} · {secs[0][1]}")
            return
        sel = 0
        ids = [x[0] for x in secs]
        if start.startswith("instructions:"):   # the cockpit menu's "Edit this role's instructions"
            self.instructions(start.split(":", 1)[1])
            return
        if start in ids:        # the palette opened one section: back from it closes the screen
            self.section(start, secs[ids.index(start)][1])
            return
        while True:
            rows = [(t, "", h) for _, t, h in secs]
            how, sel = self.choose(TITLE, rows, sel,
                                   "↑↓ move · Enter open · q quit")
            if how in ("quit", "back"):
                return
            if how == "enter" and self.section(secs[sel][0], secs[sel][1]) == "quit":
                return

    def guarded(self, fn: Callable[[], str]) -> None:
        try:
            self.msg = fn()
        except (C.ConfigError, G.RegistryError, ValueError, OSError) as e:
            self.msg = f"not changed: {e}"

    def section(self, sid: str, title: str) -> str:
        sel = 0
        while True:
            items = self.m.items(sid)
            rows = [(it.label, row_value(it), it.hint) for it in items]
            how, sel = self.choose(title, rows, sel)
            if how in ("quit", "back"):
                return how
            it = items[sel]
            if how == "default":
                if it.kind in ("field", "home", "project"):
                    self.guarded(lambda: self.m.reset(it.key))
                elif it.kind == "plugin-field":
                    self.guarded(lambda: self.m.reset_plugin(it.key))
                continue
            if it.kind == "action":
                if self.action(it) == "quit":
                    return "quit"
            elif it.kind in ("account", "plugin"):
                sub = ("account:" if it.kind == "account" else "plugin:") + it.key
                if self.section(sub, f"{title} › {it.label}") == "quit":
                    return "quit"
            elif it.kind == "acct-pause":
                self.guarded(lambda: self.m.pause_account(it.key, it.label == "Pause"))
            elif it.kind == "acct-clear":
                self.guarded(lambda: self.m.pause_account(it.key, False))
            elif (setter := logins.get().settings_set(self.m, it.kind)) is not None:
                if self.edit_field(it, setter) == "quit":
                    return "quit"
            elif it.kind == "plugin-field":
                if it.choices == ("true", "false") and not it.typed:      # a switch: Enter flips it
                    self.guarded(lambda: self.m.set_plugin(it.key, "false" if it.value in ("on", "true") else "true"))
                elif self.edit_field(it, self.m.set_plugin) == "quit":
                    return "quit"
            elif it.kind == "plugin-cmd":
                self.plugin_cmd(it)
            elif it.kind == "role":
                self.guarded(lambda: self.m.toggle_role(it.key))
            elif it.kind == "new-role":
                name = self.ask("new role name (lowercase)")
                if name:
                    src = self.ask("start from which role", "developer")
                    if src is not None:
                        self.guarded(lambda: self.m.new_role(name, src))
            elif it.kind == "instructions":
                if self.instructions(it.key) == "quit":
                    return "quit"
            elif it.kind == "register":
                self.guarded(self.m.register)
            elif it.kind == "roles-link":
                if self.section("roles", "Roles") == "quit":
                    return "quit"
            elif it.kind == "rename":
                new = self.ask(f"New name for {it.value}")
                if new and new.strip():
                    self.guarded(lambda: self.m.rename(new))
            elif it.kind in ("field", "home", "project"):
                if self.edit_field(it) == "quit":
                    return "quit"

    def action(self, it: Item) -> str:
        try:
            how, text = self.m.run_action(it.key)
        except (C.ConfigError, G.RegistryError, ValueError, OSError) as e:
            self.msg = f"not done: {e}"
            return ""
        self.scr.clear()            # a started process may have written to the terminal
        if how == "view":
            self.view(it.label, text)
            self.msg = f"{it.label}: done"
        else:
            self.msg = text
        return ""

    def plugin_cmd(self, it: Item) -> None:
        """`ak <plugin> <sub> [args]` in the terminal itself (it may ask, e.g. a typed phrase), then Enter back."""
        name, sub = it.key.split(":", 1)
        args = [name, sub]
        for n in it.value.split():
            v = self.ask(n.strip("<>"))
            if not v:
                return
            args.append(v)
        self.c.def_prog_mode()
        self.c.endwin()
        print(f"$ ak {' '.join(args)}", flush=True)
        self.m.cli(args, tty=True)
        print("\n(Enter: back to settings)", flush=True)
        sys.stdin.readline()
        self.c.reset_prog_mode()
        self.scr.clear()
        self.msg = f"ran ak {' '.join(args)}"

    def edit_field(self, it: Item, setter: Callable[[str, str], str] | None = None) -> str:
        setter = setter or self.m.set_value
        if it.choices:
            opts = list(it.choices) + (["(type a value)"] if it.typed else [])
            cur = it.value if it.value in opts else ""
            how, i = self.choose(f"{it.label}: now {row_value(it)}", [(o if o else '"" (the default)', "", it.hint)
                                                                for o in opts],
                                 opts.index(cur) if cur in opts else 0)
            if how != "enter":
                return how
            if opts[i] != "(type a value)":
                self.guarded(lambda: setter(it.key, opts[i]))
                return ""
        text = self.ask(it.key, "" if it.value.startswith("(") or it.value == '""'
                        else it.value.removesuffix(" (default)"))
        if text is not None:
            self.guarded(lambda: setter(it.key, text))
        return ""

    def instructions(self, name: str) -> str:
        sel = 0
        while True:
            acts = self.m.role_actions(name)
            how, sel = self.choose(f"{role_label(name)}: instructions", [(a[0], "", " ".join(["ak", *a[2]]) if a[1] != "prefs"
                                                              else "One line, added under '## My preferences'")
                                                             for a in acts], sel)
            if how in ("quit", "back"):
                return how
            label, kind, args = acts[sel]
            if how != "enter":
                continue
            if kind == "prefs":
                line = self.ask(f"{name} should")
                if line:
                    self.guarded(lambda: self.m.add_preference(name, line, args[0]))
            elif kind == "tty":
                self.c.def_prog_mode()
                self.c.endwin()
                self.m.cli(args, tty=True)
                self.c.reset_prog_mode()
                self.scr.refresh()
                self.msg = f"back from the editor ({name})"
            else:
                out = self.m.cli(args)
                if args[1] == "reset":
                    self.msg = out.splitlines()[0]
                else:
                    self.view(f"ak {' '.join(args)}", out)


def open_screen(root: Path | None, start: str = "") -> int:
    import curses
    model = Settings(root)
    if root:
        model.cfg()   # a missing or broken config fails here, before the terminal is taken
    curses.wrapper(lambda scr: Screen(scr, model).run(start))
    return 0


# ------------------------------------------------------------------ the command palette (palette.py's registry)

def palette_entries() -> list:
    """One palette entry per control in Team and schedule (and home up/down), so `:` finds them by name
    ("digest", "stop team", "web"). The menus themselves ("Settings: <menu>") are the board pane's entries."""
    from agentrykit import palette as PL
    root = util.find_project_root()
    root = root if root and util.config_path(root).is_file() else None
    out = []
    m = Settings(root)
    try:
        acts = (m.team_items() if root else []) + m.home_actions()
    except Exception:  # noqa: BLE001 - a broken config: no actions listed
        acts = []
    seen = set()
    for it in acts:
        if it.kind != "action" or it.key in seen:
            continue
        seen.add(it.key)

        def go(ctx, aid=it.key):
            how, text = Settings(ctx.root).run_action(aid)
            ctx.say(text)
        out.append(PL.Entry(f"settings.do.{it.key}", it.label, group="Settings", hint=it.hint, run=go))
    if root:
        out += logins.get().team_palette(lambda ctx: open_screen(ctx.root, "team"))
        out.append(PL.Entry("settings.digest", "Digest window", group="Settings",
                            hint="How often the top chat is woken: Team and schedule", run=lambda ctx: open_screen(ctx.root, "team")))
    return out


def _provide() -> None:
    try:
        from agentrykit import palette as PL
    except ImportError:
        return
    PL.provide(palette_entries)


_provide()


def _cmd(a) -> int:
    root = util.find_project_root()
    if a.action == "guide":
        owner = "the owner"
        if root and util.config_path(root).is_file():
            owner = C.load(root).get("project.owner") or owner
        print(LEAD_GUIDE.format(owner=owner, login=logins.get().guide_line), end="")
        return 0
    if not root or not util.config_path(root).is_file():
        root = None     # outside a project: the machine-wide Home section
    if not sys.stdin.isatty():
        print("ak settings: needs a terminal (or use ak config / ak roles)", file=sys.stderr)
        return 2
    start = getattr(a, "section", "") or ""
    if root and getattr(a, "role", ""):
        start = f"instructions:{a.role}"
    try:
        return open_screen(root, start)
    except (C.ConfigError, G.RegistryError) as e:
        print(f"ak settings: {e}", file=sys.stderr)
        return 2


def register(sub) -> None:
    p = sub.add_parser("settings", help="change any setting from a menu (the cockpit's s key); `guide` = the top chat's map")
    p.add_argument("action", nargs="?", default="open", choices=("open", "guide"))
    p.add_argument("--section", default="", help="open straight at one section (e.g. instructions, project)")
    p.add_argument("--role", default="", help="open straight at this role's instructions")
    p.set_defaults(func=_cmd)
