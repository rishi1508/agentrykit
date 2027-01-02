# Settings without commands

Every setting can be changed from inside AgentryKit, two ways. Both call the same code as the CLI
(`ak config`, `ak roles`), so a value the CLI refuses is refused here too, and a change is saved at once:
dispatch and the watcher re-read the config on their next tick, so it is in use within about a minute
(a chat that is already running keeps the model and tools it started with).

On the screen each row is a plain label and its value; `(default)` marks a value nobody set. The line under
the list gives the help, the built-in default and the config key. Keys the kit writes itself (`kit.*`,
`system.*`, `commands.gate_verified`) are not offered; `ak config show` still prints them.

```
Change anything: press s, or just ask the lead.
```

That line shows on the first `ak cockpit` start and under `ak` with no arguments.

## 1. The settings screen

Press `s` on the cockpit's board pane (the footer says so), or run `ak settings` in any terminal inside the
project. Outside any project, `ak settings` opens the Home section straight away (machine-wide
settings only). Arrow keys (or `j`/`k`) move, Enter opens or changes, `d` puts a field back to its default, `←` or
Esc goes back, `q` quits. Every field shows its current value; the line under the list is its one-line hint.

| Menu | What is in it |
| --- | --- |
| Roles | every shipped and custom role, `on`/`off` (Enter flips it; turning one off says how many of its tickets wait), and `+ new custom role` (name, then the role it starts from) |
| Role instructions | per role: add a preference line (this project, or all your projects), edit in `$EDITOR` (project or user layer), show the layers, diff against the shipped brief, reset either layer ([ROLES](ROLES.md)) |
| Models and effort | `models.*`, and each enabled role's `model` and `effort` (empty = the default, shown as `(default: opus)`) |
| Caps | `limits.*` and each enabled role's `cap` |
| Gate command | `commands.*` |
| Team and schedule | Start the team (`ak resume` + `ak up`), Stop the team (`ak stop`), Team status; the digest window (`lead.digest_minutes`) and quiet hours (`schedule.quiet_hours`); Open the web page (starts it if needed; the screen shows the address only, never the key, and a chat is refused) |
| Claude login | `claude.config_dir`, then the login itself: `ready`, `paused`, `limited until HH:MM` or `resting`. Enter on it: Pause/Resume (dispatch starts nothing while it is paused) and Clear the limited mark |
| Budget | `budget.*` |
| Everything else | every other key in the schema (approvals, lead, schedule, report, merge, launch, guard, watch, tokens, init, mcp, system) and each enabled role's other keys (kind, autocompact, mcp, skills, merges, tools) |
| Plugins | each installed plugin (or `off`): its settings from the plugin's own schema (a switch flips on Enter, `d` resets, the plugin's own check refuses a bad value), table settings as a count, and `Run: ak <plugin> <command>` rows that run its commands in this terminal (asking for any argument), then Enter comes back |
| This project | its `priority` among your projects (first / high / normal / low) and `paused` (no new worker chats), the same row `ak projects priority\|pause\|resume` change; unregistered, it offers `+ add to the machine registry` |
| Home (all projects) | the `[home]` table of the machine registry `projects.toml`: `assistant_name` (`(not asked yet)` until `ak home` asks), `max_chats` (16, 1-32, all projects together; a ceiling, usage pacing throttles below it), `pace_target_pct` (85, 80-85), `autocompact_k` (400, 100-400: auto-compact limit of Home's main chat in thousand tokens, from its next start; it compacts about 32k earlier), `web_port` (0 = pick a free one; the last port is reused when free), `open_browser` (0: `ak home` prints the link; 1 opens the page), `idle_close_min` (20), `tick_sec` (30), `digest_hour` (7, -1-23: the hour the ticker builds `_home/digest.md`; -1 = never). `d` puts one back to its default |

A field with fixed values (true/false, an effort, a mode) opens a pick-list; a model field offers the aliases
and `(type a value)` for a full model id; anything else is a line you type (Ctrl-U clears it, Enter saves,
Esc cancels). A refused value shows `not changed: <why>` and leaves the file as it was.
Every menu, and each Team and schedule action plus `home up`/`home down`, is also in the command palette
(`:` on the board pane): type "stop team" or "web". The walk in `tests/test_settings_controls.py`
drives these controls from keys alone; its screens are in `docs/captures/settings-*.txt`.
Every key in [CONFIG](CONFIG.md) is in exactly one menu (a test checks it); This project and Home write the
machine registry, never `.agentrykit/config.toml`.

## 2. Ask the lead

Say it in plain words in the lead chat. The lead runs `ak settings guide` (a short map of requests to
commands), runs the command, and confirms in one line. It never edits `.agentrykit/` files by hand.

The guard keeps this narrow ([SAFETY](SAFETY.md)): under `approvals.settings`, only the lead chat may run
`ak config set|unset` and `ak roles enable|disable|new|set|reset|edit`; worker chats get a block. Even the
lead cannot change the keys that loosen the guard or reach outside the repo (`approvals.*`, `guard.*`,
`launch.permission_mode`, `commands.deploy|release`, `merge.push|remote`) or use `--force`: those stay
yours, from the settings screen or your own terminal. Everything else the guard blocks stays blocked.

### Example set (each checked by hand)

Each request below was run as the lead's command in a scratch project, through the guard with the lead's
role, and the result read back.

| You say | The lead runs | Result |
| --- | --- | --- |
| show my settings | `ak config show` | allowed; prints the effective config |
| add a QA role | `ak roles enable qa` | allowed; `enabled qa (up to 1 at once, ...)` |
| turn off growth | `ak roles disable growth` | allowed; `disabled growth; its brief files are kept` (lists open tickets if any) |
| make the reviewer stricter | `ak roles edit reviewer --add "Request changes when a path has no test"` | allowed; line added under `## My preferences` in the project layer |
| a new docs role | `ak roles new docs --from developer` | allowed; brief written and role enabled |
| use sonnet for docs tickets | `ak roles set docs model sonnet` | allowed; `roles.docs.model = "sonnet"` |
| allow 3 developers | `ak roles set developer cap 3` | allowed; `roles.developer.cap = 3` |
| more effort for the reviewer | `ak roles set reviewer effort high` | allowed |
| use sonnet by default | `ak config set models.default sonnet` | allowed |
| the gate is npm test | `ak config set commands.gate "npm test"` | allowed |
| keep usage under 70% | `ak config set budget.pace_target_pct 70` | allowed |
| undo my reviewer changes | `ak roles reset reviewer` | allowed; project override removed |
| back to the default model | `ak config unset models.default` | allowed |
| let the agents push | `ak config set approvals.push false` | **blocked**: `approvals.push is the human's to change`; the lead tells you to press `s` |
