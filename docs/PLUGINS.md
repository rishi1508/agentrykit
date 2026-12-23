# Plugins

A plugin is a small Python package that adds behaviour the kit deliberately leaves out: a usage
source of your own, a background refresh, its own `ak <name>` command, extra doctor checks. It runs as
you, with everything you can do, so the kit shows you what it asks for before it installs. The guard
stops worker chats from installing, enabling or changing one; the top chat and the lead may ([SAFETY](SAFETY.md)).

Nothing here applies until you install a plugin. With no `plugins.json` the kit imports nothing and
behaves exactly as before. `AGENTRYKIT_NO_PLUGINS=1` turns every plugin off for one run.

## Where things live

| What | Path |
|---|---|
| Plugin code | `$XDG_DATA_HOME/agentrykit/plugins/<name>/` (a copy, hashed at install) |
| Registry | `$XDG_CONFIG_HOME/agentrykit/plugins.json`: what is installed, its hash, the grants you confirmed, the projects it is on for |
| Plugin config | `$XDG_CONFIG_HOME/agentrykit/plugins/<name>.toml` (mode 0600) |
| Plugin state | `<state>/plugins/<name>/` per project: logs, duty timestamps |

The project's `.agentrykit/config.toml` never names a plugin, so teammates without it see nothing.

## Install and manage

```
ak plugin add <path|git-url> [--ref <tag|sha>] [--link] [--project | --all-projects]
ak plugin list | show <name>
ak plugin enable|disable <name> [--project <id> | --all-projects]
ak plugin remove <name> [--keep-config]
ak plugin config <name> path|show|get <key>|set <key> <value>|validate
ak plugin run-duty <name> <duty>      # what the watcher runs; handy for debugging
```

`add` copies the code (or clones the git URL at `--ref`, recording the commit), never runs it, and
prints a consent screen: the hooks it will use, the commands it runs, the guard rules it adds and the
ones it asks to relax. You type the plugin's name to accept. Relaxations and command-running plugins
are never installable without a terminal. Changing a file in the plugin dir later turns its hooks off
until you run `ak plugin add` again (the doctor says so).

## Writing one

```
acme-tools/
  ak-plugin.toml
  acme_tools_plugin.py
```

```toml
[plugin]
name = "acme-tools"
version = "0.1.0"
api = 1
requires_kit = ">=0.2.0"
module = "acme_tools_plugin"
summary = "Refreshes the acme-app usage file and adds a worker slot when it is quiet."

[hooks]                 # anything not declared here is refused when the plugin loads
cap_bonus = true
usage = false
duties = ["refresh"]
command = true
config = true
doctor = true

[runs]
external_commands = false
network = false
writes_outside_state = []

[[guard.deny]]
pattern = '\bak\s+acme-tools\s+arm\b'
why = "arming is for the human"
```

The module has one entry point:

```python
from agentrykit import plugin_api as PA
from agentrykit.config import Field

def register(api):
    api.config_schema({"prefer": Field("str", "", "what to look at first")})
    api.cap_bonus(bonus)
    api.duty("refresh", 300, refresh)          # every 5 min, floor 60 s
    api.command(build_cli)                     # adds `ak acme-tools ...`
    api.doctor(lambda ctx: [PA.Check("ok", "usage file", "fresh")])

def bonus(ctx):                                # fast: read what the duty precomputed
    quiet = ...                                # e.g. from ctx.state_dir
    return PA.CapBonus(1, {"developer": 1}, "quiet hours") if quiet else None

def refresh(ctx):
    (ctx.state_dir / "usage.json").write_text("{}")
    ctx.log_event("refreshed")

def build_cli(parser):
    parser.add_argument("what", nargs="?", default="status")
    parser.set_defaults(handler=lambda args, ctx: print(ctx.running()) or 0)
```

`tests/fixtures/plugins/sample/` is a complete example that uses every hook.

## Hook points (plugin API 1)

**Cap bonus.** Returns `CapBonus(max_chats, roles, reason)` added to `limits.max_chats` and the role
caps. It is clamped by `limits.plugin_cap_bonus_max`, which is `0` until you raise it in the project
config, so a plugin cannot add concurrency on its own. `limits.mem_floor_gb` still applies.
When a fresh machine allotment (`_home/allot.json`) caps the project, the bonus adds to that cap,
and never to an allotment of `0` (a usage window is at its target).

**Usage.** `api.usage(fn)`: `fn(ctx)` returns `Usage((Window(name, used_pct, resets_at, burn_pct_per_h), ...))`
for the current login, or `None` to let the kit try `capacity.usage_command`, then its token
estimate (`capacity.window_tokens`). It is the first link of the usage chain the machine allotment
reads; only one plugin may answer, and an exception or a call over 2 s counts as `None` with one alert
per hour. Declare it as `usage = true` under `[hooks]`.

**Duties.** Background jobs the watcher runs after each dispatch pass, each in its own subprocess
(`ak plugin run-duty`), with timeout `min(every_sec, 300)`, one at a time per duty, output appended
to `duty-<name>.log` in the plugin's state dir. A crash or hang cannot stop the watcher; three
failures in a row raise one alert. `watch.plugin_duties = false` stops all duties.

**Command.** `ak <name> ...`. You fill the argparse parser; handlers get `(args, ctx)`. A plugin
cannot add to or shadow a built-in command. `ak --help` lists plugin commands under "plugins:".

**Config.** A flat schema of `config.Field` (the kit's own types, plus `tables`: a list of tables
with an `item` sub-schema) plus an optional `validate(tree) -> (errors, warnings)`. `ak config validate` checks
it too. An invalid config turns that plugin's hooks off and is a doctor fail; the kit carries on.

**Doctor.** `ak doctor` gains a plugins section: hash, versions, import, declared hooks, config,
file mode. Your own checks show as `plugin:<name> <check>`; an exception in them is one
warning line.

**Panel.** `api.panel(title, render, actions)` adds a view to the cockpit board pane: press `v`
there (or find it with `:`), Tab or ←/→ moves between panels, Esc goes back. `render(ctx, width, height)` returns lines
(clipped; an exception shows as one line). `actions` maps one key (not q ? j k h l v : Tab Space) to
`(label, fn(ctx))`; the footer, the `?` overlay and the `:` palette list them, and `fn` runs in a normal terminal (it may ask a
question) and returns a one-line result. Declare it as
`panel = true` under `[hooks]`; an installed plugin needs `ak plugin add` again to get the grant.

**Context** (`ctx`, given to duties, commands and doctor checks) is the only kit surface a plugin
should use: `root`, `project_id`, `now`, `cfg`, `plugin_cfg`, `state_dir`, `running()`,
`limited()`, `mark_limited(account, until_iso, reason)`, `requeue(ticket_id, note)`,
`retire_chat(pane, reason)`, `alert(what, detail)`, `log_event(kind, **fields)` and
`run(argv, timeout)` (a list, never a shell string). It cannot write the project config, change
approvals or start chats.

## Guard rules

The guard reads plugin rules from the registry (what you confirmed at install), never from the plugin
directory, and only for plugins enabled for the project.

- `guard.deny` patterns block matching commands in agent chats (`plugin <name>: <why>`).
- `guard.allow` may relax `messages`, or `settings` for the plugin's own config file only. The pattern
  must match the whole command segment, so `allowed && git push` is still blocked.
- `push`, `tag`, `deploy`, `release`, `money`, `delete_data` and the secrets rule can never be relaxed;
  `add` refuses such a rule and the guard ignores one written into the registry by hand.
- A broken registry loosens nothing: no allow rule applies and `ak <plugin> ...` is blocked for
  agents until it is fixed.

A plugin whose work runs in the watcher needs no allow rule at all: the guard only sees agent chats.
