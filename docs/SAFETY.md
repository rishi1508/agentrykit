# Safety

Agents run unattended, so the kit is safe by default and only as open as your config says. How much that
means depends on the tier your machine runs. `ak doctor` names it on its first line (`ak strict status` too).

## The three tiers

| tier | chats run as | what holds them | needs |
|---|---|---|---|
| **strict** (recommended) | a second Unix user, `ak-agent` | the kernel: file modes and uid. Your keys, approvals, trust hashes, main checkout and credentials are not readable or writable by that user | `sudo` once (`ak strict setup`, then `ak strict on`) |
| **contained** (the default where it works) | you | Claude Code's OS sandbox around each shell command, plus the guard | `bubblewrap` and `socat` on Linux, nothing on macOS |
| **guard only** | you | the guard hook, which reads commands | nothing |

What each does **not** cover:

- **Strict**: the gate and every merge still run on your side, as you (the `ak-gate` user exists but nothing
  runs as it yet), so a chat that edits a script your gate command calls gets that code run as you at merge:
  read the diff before you merge. A chat can read the Claude login it runs on (it has to). Nothing limits the
  network, so a chat can still send out what it can read. All chats share the one `ak-agent` user, so one can
  disturb another. Pushing, tagging, deploy and release stay yours: the chat has no credentials for them; akd
  pushes or deploys for it only what approvals.push|deploy|release (your copy too) allow. It refuses a repo or state dir on a file system that
  ignores Unix modes (WSL2's `/mnt/c`). Not a defence against root or a hostile kernel.
- **Contained**: it runs as you, so it protects only the paths it names (`_owner/`, `_home/`, credential
  folders, the chat's own Claude login); a path it does not name is readable. It confines the Bash tool only:
  Claude's Read, Edit and Write tools get deny rules, not the kernel. The git object store is writable.
  Owner-only verbs (`ak answer`, `ak review`, ...) tell a chat from you by its environment and process tree,
  which a process that leaves the tree with a fresh terminal gets round. On a kernel that will not let
  `bubblewrap` make a user namespace it is not available, and the tier falls back to guard only.
- **Guard only**: a seatbelt, not a sandbox. A program a chat writes to a file and runs is not read; a chat
  runs as you, so anything you can read it can read, and the same process-tree limit applies to the owner-only
  verbs. It stops mistakes and shortcuts, not a determined chat.

For untrusted code, a hostile repo or tickets from people you do not know, use a separate machine or VM in
any tier. Your own Claude session is not a boundary either way: the kit guards its chats, not you.

## What is blocked out of the box

The guard is a Claude Code PreToolUse hook (`ak guard install|uninstall|status`; `ak guard test "<command>"`
shows what it would say). How it is wired:

- `ak launch` hands the hook to every chat it starts, so it holds in each worktree. `ak init` also writes it
  to `.claude/settings.local.json`, which is this machine's file and is kept out of git (the hook names this
  machine's Python and kit). An entry left in the committed `.claude/settings.json` by an older version is
  moved out on the next install.
- It applies only to the kit's chats (`AGENTRYKIT_ROLE` is set). Your own Claude Code session in the same
  repo is not guarded.
- The hook runs the kit's own `guard.py` by absolute path with an isolated Python (`-I`). It does not look
  `ak` up on PATH, import anything from the folder the chat is in, or load plugins, so a folder named
  `agentrykit`, a script named `ak` or a plugin cannot stand in for it.
- Input it cannot read, or a crash, blocks the call.
- `ak guard uninstall`, `ak uninstall`, the keys that loosen the guard (`approvals.*`, `guard.*`, ...) and
  plugin changes are refused inside a chat, by the commands themselves as well as by the hook. The human
  runs them in their own terminal.

It reads each command twice: as text, and parsed the way the shell reads it, so quoting (`g""it push`),
`eval`, `sh -c`, `xargs`, `env`, git aliases, `$(...)` and here-documents do not hide a command. What it
cannot read it blocks: a command named by a variable, a shell fed from a pipe, unbalanced quotes. Inline
code (`python -c`, `node -e`, ...) that names Claude settings, the kit's files, tickets or `.git` is blocked.
`main` moves only through `ak merge`: commits, merges and resets in a checkout that is on `main`,
`git update-ref`, `git branch -f main`, `git push .` and fetching into `main` are refused.

**The guard is a seatbelt, not a sandbox.** It stops the mistakes and the shortcuts an agent takes; a program
the agent writes to a file and runs is not inspected. For untrusted code or a hostile repo, run the kit in a
container or VM.

It refuses, with a reason the agent sees:

| Approvals key | Blocked while the key is `true` |
|---|---|
| `push` | `git push`, `gh repo sync` |
| `tag` | creating a tag (listing is fine), `gh release create/upload/edit/delete` |
| `deploy` | `commands.deploy`, and common deploy/publish tools (`kubectl apply`, `terraform apply`, `helm upgrade`, `docker push`, `npm publish`, `twine upload`, hosted-platform deploy CLIs, ...) |
| `release` | `commands.release` |
| `messages` | `gh pr/issue comment/create/review/merge`, mail commands, chat webhooks |
| `money` | payment-provider API calls and payment CLI writes |
| `settings` | edits to the project's Claude settings, `.agentrykit/config.toml` and the guard itself; `ak config set\|unset` and `ak roles enable\|disable\|new\|set\|reset\|edit` from any chat but the lead; for the lead, the keys that loosen the guard (`approvals.*`, `guard.*`, `launch.permission_mode`, `commands.deploy\|release`, `merge.push\|remote`) and `--force` ([SETTINGS](SETTINGS.md)) |
| `delete_data` | `DROP`/`TRUNCATE`, `rm -rf` outside the chat's worktree, the kit's state dir and the temp dir |

Always blocked, whatever the config says: reading secrets (SSH and cloud keys, `.env` files,
`*.pem`/key files), `pkill`/`killall`/`kill -1`, a tmux kill-server, kill-session or kill-window that does
not name its own socket (`env -u TMUX tmux -L <name> kill-server`; inside a pane `$TMUX` beats `TMUX_TMPDIR`, so a
bare one stops the tmux server your cockpit runs on; `ak doctor` lists such lines in the repo), `git reset --hard` to a remote, `git clean -x` in the main
checkout, `--no-verify`, force pushes (`-f`, `--force`, a `+ref` refspec) and the pushes that remove or
mirror history (`--delete`, `:ref`, `--mirror`) even when `approvals.push` is off, `sudo` and `chmod 777`, piping a download into a shell, and anything
matching your `guard.extra_deny` regexes.

The machine-wide main chat (`ak home`) gets a stricter set on top, rule set `home`: its shell runs only
`ak ...`, read-only commands (`ls`, `cat`, `grep`, `jq`, ...) and `git -C <registered project> log|status|diff|show`,
with no `$(...)`, backticks or background `&`; it writes only inside its own folder (`_home/`). It acts on a
project only through `ak projects act|say`, which notes and logs every change.

There is **no unlock file**. To allow something, a human edits `[approvals]` (the guard stops agents
from editing it themselves).

Plugins ([PLUGINS](PLUGINS.md)) run as you. Worker chats cannot add, enable, remove or reconfigure one, nor edit
the registry, plugin code or plugin config; the top chat and the lead can (trusted mode, below). A plugin that
relaxes a guard rule or runs commands installs only at a terminal, where you type its name. A
plugin may add guard blocks and may relax only `messages` (or `settings` for its own config file),
with patterns that must match a whole command segment; `push`, `tag`, `deploy`, `release`, `money`,
`delete_data` and secrets can never be relaxed.

**Trusted mode (the top chat and the lead).** The roles in `guard.trusted_roles` (default the assistant and the
lead) work close to a plain Claude Code session. The guard keeps only its hard blocks for them: push,
tag, release, deploy and the configured commands (with money and messages, the owner's approvals); force
pushes and `main` moved, renamed, deleted, committed to or reset outside `ak merge`; `rm -r` of `/`, `~`, the
repo root or a whole checkout, and `git clean -x` in the main checkout; secrets. The owner's folder, `_home/`,
`.git` internals and ticket files stay closed too. Everything else is open to them: Claude settings, the kit
config, the guard and the kit's code, plugins and team settings, `ak freeze`, commands built from variables or
`$(...)`, pipes into a shell, `xargs`, `find -exec`, git aliases and `-c`, and deletes by exact path. The hard
blocks are still applied to whatever of such a command is readable. Workers keep the full rule set. The OS sandbox
(contained tier) also lets the `guard.edit_kit_roles` chats write the kit's own checkout, its `../agentrykit-*`
worktrees, the kit repo's .git (never `refs/heads/main`) and the temp dir, so they can change and test the kit.

## 47 mode (no guardrails)

For a project you fully trust, 47 mode takes every limit off. Every chat of that project (the Assistant, the
lead, workers, and Home's main chat when it is the machine default) then gets:

- the full tool set, your own settings (user hooks, plugins, skills, memory), the account's connectors;
- no permission prompts, no OS sandbox, and no idle close of the top chat;
- a guard that allows everything: push, deploy, secrets, sends, `git` on main, killing processes. One rule about
  the machine, not about trust, stays: heavy runs go through the queue (below).

| Turn it on | Command (in your own terminal) |
|---|---|
| One project, always | `ak config set launch.mode47 true` (in that project) |
| Every project, always | `ak profile set launch.mode47 true` |
| Keep one project safe while the default is on | `ak config set launch.mode47 false` (in that project) |
| Only the chats one command starts | `ak --47` (for example `ak --47` to open the cockpit) |

Off again: `ak config unset launch.mode47` / `ak profile unset launch.mode47`.

Only you can switch it. The switch is kept in the owner's folder (`<state>/agentrykit/_owner/mode47.json`),
which no chat can read or write; the `launch.mode47` line in the config files only shows it, so a chat that
edits a config file, or a cloned repo that ships `mode47 = true`, turns nothing on. `ak --47` gives the chats it
starts a run token from that folder; a chat cannot mint one, and a command that names `AGENTRYKIT_47` is
refused outside 47 mode. A running chat keeps the mode it started with: restart it (or close the cockpit and
open it again) after switching. Strict mode (a separate Unix user) is not lifted by 47 mode.

Heavy runs go through the queue, in every mode and for every chat: a command that starts whole-suite `vitest` or
`pytest`, `playwright test` or a `gradle` build, test, assemble or lint on its own is refused, with the
`ak slot run -- ...` line to copy. Up to five named test files run directly. Script files are not looked into.
A release is never held up: `gradle` release builds (`assembleRelease`, `bundleRelease`) pass, and
`AK_HEAVY_OK="why"` in front of any command lets it through and logs it (`guard.heavy_ok` in `state/events.jsonl`:
command, chat, ticket, reason). An empty reason does not count.
`guard.heavy_queue = false` turns it off; `guard.heavy_words` is the list of programs (add `tsc` and `vite` for type
checks and builds), `guard.heavy_hint` your project's own command to name in the refusal,
`guard.pause_file` a file that, while it exists, stops runs of a few named files too.

**Deletes that would stop a chat.** Claude Code asks before an `rm` when it cannot tell what an empty variable would
make it hit, and the chat stands still until somebody answers. In every kit chat, 47 mode too, the guard refuses the usual
forms first (`rm $A/$b`, `$A/{b,c}`, `$A/*`, `$D` set from a command other than `mktemp`) and names the spelling that passes:
a literal path or `"${A:?}"`. It only ever says no; literal paths are never caught by it.

Apart from that, in 47 mode the assistant or lead chat has no kit blocker at all (whoever sets that permission mode
accepts the risk): every owner verb runs for it, `ak answer`, `ak review --approve`,
`ak merge --accept-main` and `--sync-remote`, `ak trust`, `ak config set`
and `ak profile set` of any key (approvals.*, channel.enabled), `ak roles set`, `ak strict`, plugins and the web
key rotation. The approvals list does not stop it: it acts and reports in one line. The one exception is turning
47 mode on (`ak --47`, `launch.mode47 true`); turning it off is allowed. Workers and reviewers keep every limit.
Each `ak merge --accept-main` and `ak trust` by a chat is logged with the chat's name, posted on the
channel and listed under "Accepted for you" in the task pane until you run it yourself.

## Approvals

`[approvals]` lists what needs the owner's explicit word: push, tag, deploy, money, messages, settings,
release, delete_data. All default to `true`. Every role brief repeats them, and the lead batches the
questions. `commands.release` and `commands.deploy` are empty by default, which means **forbidden**:
no role may release or deploy until you name the command.

## Permission mode

`launch.permission_mode`:

- `bypass-with-guard` (default): chats run without permission prompts, so they can work unattended. The
  launcher falls back to `acceptEdits` when the guard hook is not installed, and `ak doctor` flags it.
  The hook fails closed: if the guard crashes or cannot read the call, the call is blocked with
  "run ak doctor", never let through.
- `acceptEdits`: file edits are auto-approved and commands prompt. Safer, but a chat can stall on a
  prompt nobody is watching.
- `default`: Claude Code's normal prompts.

## Contained (on by default where it works)

`launch.sandbox = "auto"` (the default) runs every chat's shell commands in Claude Code's own OS sandbox
wherever it really works (bubblewrap and socat with user namespaces on Linux and WSL2, Seatbelt on macOS).
`ak doctor` names the result: **contained**, or **guard only** with the reason (for example a kernel that
does not let bubblewrap make a user namespace). `"worktree"` forces it on (a machine without it refuses to
start chats); `"off"` is guard only.

- a command cannot read `agentrykit/_owner/` (your keys and decisions), `agentrykit/_home/`, `~/.ssh`,
  `~/.gnupg`, `~/.aws`, `~/.config/gh`, `~/.git-credentials`, `~/.netrc`, `~/.npmrc`, `~/.pypirc`, other
  common credential folders, or the chat's own Claude login; the chat's Read, Edit and Write tools get the
  same paths as deny rules;
- a command may write only inside the chat's own worktree, the kit's state dir (so `ak board` works) and,
  in the repo's shared git dir, only what a commit on its own ticket branch needs: that worktree's admin
  folder, the object store and the `agentrykit/<ticket>` refs. Main's ref, `config`, hooks and
  `packed-refs` are read-only to it, and a chat in the main checkout cannot write its `.git` at all;
- `launch.sandbox_domains` lists the only domains a command may reach; empty leaves Claude Code's own
  network rules;
- a command that cannot run inside the sandbox fails; it never falls back to running outside it.

Only you change these keys; the guard blocks a chat that tries. What it does **not** do, honestly:

- It confines the Bash tool only. Claude's Read, Edit and Write tools are not sandboxed: they get the deny
  rules above (Claude Code's path rules, not the kernel), the guard hook and the permission mode.
- It runs as you. A path missing from the lists above is readable, and the object store is writable (a
  chat could add objects, not move main).
- It does not limit CPU, memory or the Claude API calls the chat itself makes.
- Your gate, test and setup commands must work inside it; one that writes to a cache outside the
  worktree (a global npm or pip cache) fails until you point the cache into the worktree, or set
  `launch.sandbox = "off"` for that project.
- The *strict* tier (below) is the real boundary;
  contained is the best that one user can do.

For untrusted work (tickets from people you don't know) use a separate machine or VM, not this setting.

## Strict (recommended)

```bash
ak strict setup --dry-run   # every command it would run, and every file, changing nothing
ak strict on                # setup for what is missing, then the switch; asks before it runs
ak strict status            # tier, whether setup is done, akd
```

What it sets up: the users `ak-agent` (runs chats) and `ak-gate`, the group `ak-agents` (you are in it), the
broker's folder `/var/lib/agentrykit/<you>`, two root-owned entry scripts under `/opt/agentrykit/libexec`, a
copy of the kit and of `claude` the agents run, a sudoers drop-in that lets **you** step *down* to those two
users and nothing else (checked with `visudo` before it is installed), and both users in `cron.deny` and
`at.deny`. They have no password and no login shell. Run it again and it changes only what is missing;
`ak strict off` goes back to chats running as you and keeps the users; `ak strict remove` also deletes them.

What changes once it is on:

- A chat's cockpit pane runs only `sudo -n -u ak-agent <entry>`. Which role and ticket it is comes from the
  launch the broker (`akd`) recorded, matched by the kernel's pid and start time, not from anything the chat
  says; a process that leaves its tree has no launch and may only read.
- The owner's verbs (`ak answer`, `ak review`, `ak trust`, approvals, `--accept-main`) decide by
  `uid == yours`. A tmux window, `setsid`, a scrubbed environment or a fresh terminal started by a chat is still
  `ak-agent` and still refused.
- Your keys, approvals, decisions and trust hashes live in `_owner/` (trust moved to `_owner/trust/`), closed to
  everyone else. The board and the outbox go through `akd`, which signs each line with the launch's name.
- A ticket's work happens in a **clone** of an agent-side mirror of the repo, not in a worktree of your repo,
  so a chat never holds your repo's `.git`. Its commits come back to you as a git bundle
  (`refs/agentrykit/incoming/<ticket>`), and `main` still moves only through `ak merge`.
- A branch that changes a file steering later chats (`.agentrykit/**`: config, rules, roles, learned notes;
  `.claude/**`; any `CLAUDE.md` or `.mcp.json`) or a file the gate runs (`commands.gate_inputs`: the scripts
  the gate and setup commands name, `package.json` and lock files for npm, `pyproject.toml` and `conftest.py`
  for Python, the `Makefile` for make, plus any globs you list) lands only with your approval of that exact
  commit (`ak review T-n --approve`) or your own `ak merge`. This holds in every tier; in strict it is your uid
  that approves.
- One Claude login, yours. Setup shares your Claude config dir (`claude.config_dir`, else `$CLAUDE_CONFIG_DIR`,
  else `~/.claude`) with the group, so a chat can use and refresh the login but cannot change the files that
  make Claude run something (its settings, hooks, commands, agents, skills, plugins, `CLAUDE.md` and
  `.mcp.json` stay yours to write). The kit sets the
  file rights only; it never opens the login file. Claude Code, running as `ak-agent`, does.
- `ak up` starts nothing until `ak doctor` passes. `ak strict on` refuses while a ticket is in progress
  (`--park` parks them; their branches are kept and they resume in clones).
- The guard stays on as a second layer, with messages that name the right `ak` verb.

Linux and WSL2 only. On macOS strict mode is missing: `ak strict setup` says so and changes nothing, and chats run
as you, contained by Claude Code's sandbox where that works.

## After a reboot

Every claim records the machine's boot. When the machine has rebooted, dispatch and `ak doctor` treat a
ticket claimed before the reboot as lost even if tmux now has a pane with the same id (tmux numbers its
panes from `%0` again). It goes back in the queue with "lost in a reboot", and its next chat resumes the
old Claude session where one exists. A reboot is not the ticket's fault: it does not count toward
`limits.max_restarts` and adds no backoff. A ticket lost in `limits.max_restarts`
reboots in a row is blocked for you, in case the work itself brings the machine down. An already merged
ticket goes to review instead.

## Who did what

Every board note names its writer: a chat by its own name, you by your git `user.name` (else your
login). When a chat or a kit tool (dispatch, `ak do`) writes the note, it also records the person it
works for, so on a board a team shares, `ak board show` reads `acme Developer · T-12 (Asha)`. `ak doctor`
shows the name it will use. Every teammate's chats still have the same rights on a shared board; there
are no per-person permissions yet.

## Isolation

- Each ticket gets its own worktree (`ak wt new`) and a worker's brief says to stay in it. The guard does not
  enforce that for files: it stops commits, merges and resets in a checkout that is on `main`, but a chat can
  still change working files in the main checkout with the Edit or Write tool or a shell redirect (the top chat
  works there). Uncommitted edits in main are yours to see with `git status`; they do not land through the gate.
- `main` moves only through `ak merge`: a lock, a rebase, your gate command, then a fast-forward. A failing
  gate leaves `main` untouched. `ak freeze on` stops all merges; `ak freeze on "<reason>" --allow T-5` (or
  `ak freeze allow|disallow <branch or ticket>`) lets named branches through, e.g. a release's own fixes.
  `commands.pre_merge` runs just before a merge takes the gate slot (`{ticket}`, `{branch}`; a post to the team
  channel, say); it needs `ak trust` like the gate, and its failure is logged, never blocking.
- Heavy work runs through `ak slot run --kind gate|heavy|browser|emulator -- <cmd>`, which frees its slot when
  the process exits, so there is no lock for an agent to forget. `limits.kind_exclusions` keeps kinds apart
  (`"gate+browser"`: no browser beside a gate), `limits.mem_floor_next_gb` asks more free RAM of a second
  heavy job, and a slot held past `limits.<kind>_max_hold_min` is warned, then stopped `limits.hold_grace_min`
  later unless `ak slot spare <pid>` listed it. In the cockpit, `g` on the board shows the slots, the queue
  (with why each waiter waits) and the freeze; `x` spares a holder, `f` freezes or opens merges, `+` allows a
  branch while frozen.
- Gates under load: a gate stopped at `commands.gate_timeout_min` is its own result, exit 6, "not a failed
  gate: run ak merge again later, don't re-run the tests" (event `gate_timeout`, never counted as a red gate).
  The timeout counts the gate command only, never the queue. At most `[home] max_gates` (default 2) gates of all
  projects run at once on the machine (`ak slot status` shows them). With `merge.batch` (default on), the merge
  holding the gate slot gates every queued merge of its project with it (`merge.batch_max`, default 0 = no cap,
  can cap the batch), as one train that bisects on red. Before bisecting, a red train re-runs only the
  tests its gate log names as failed (pytest FAILED/ERROR `path::name`, at most 5; `commands.gate_rerun`, else
  `commands.targeted_test`) `merge.flake_reruns` times (default 1, 0 = off) on the same merged tree: only a pass
  counts as a flake, and then the set lands and the flake goes on a "flaky test" board ticket (event `gate_flake`);
  red again, or no test named, bisects as before. Next the same failed tests (those whose file main has)
  run on bare main: when main fails them too, main is red, not the train: nothing is bisected or blamed (event
  `main_red`, a note on each ticket); the merge, and the queued merges batched with it, leave the gate slot and
  its queue, so a fix gates meanwhile, and gate again whole once main moves.
  A one-ticket gate (a single gate too) does this only when every failure its log names is a test
  known red on main (a `main_red` event names it, no green main check since on a commit holding it); any
  other failure is red as before.
  Then it tries to pin the failure on one ticket before bisecting: with the same re-run command, the failed
  tests only, on main + the train minus one ticket at a time; the first tree they pass on names the suspect, and
  they must also fail on main + the suspect alone. Then the rest lands as one commit on that evidence (every other
  test passed on the whole train's tree; event `gate_pinned`, logs `gate-pin-*`) and the suspect fails, with no
  further full run. A failure it cannot re-run alone (a collection error naming no test id), more than 5 failed
  tests, a red with every ticket, or a red only with two tickets together bisects as before; `merge.bisect = false`
  turns this off too.
- `[home] one_heavy_run = 1` lets one heavy test run go at a time on the whole machine: gates, `ak slot run` heavy and browser
  jobs and main checks that run here. Order: while one run
  goes at a time, first one run of a project that waited 30 minutes without a turn; then a run with `--full-ok`, P0, a main check that waited 2 hours, the nearest `ak slot deadline`, ticket priority, arrival. Tests started
  without `ak slot run` are not seen by it.
  `= 2` lets a second one go beside it, when it is another project's and 8 GB of memory are free. While
  no other project waits, the second may be the same project's, from another ticket and checkout. A run with
  an `ak slot deadline` may take it past other projects' runs that are behind it in the queue, until one of those
  projects has waited 30 minutes without a turn. `ak slot first --before PROJECT --until ... --why ...` lets this
  project's waiting runs go before that one's until then, except in the short lane and for its runs with `--full-ok`. A ticket waits once:
  a second `ak slot run` of it is refused with one line while the first waits; `--replace` ends that one and takes its place.
- `[home] short_lane_min = 3` opens a short lane beside that one run: a job whose last successful run took at
  most 3 minutes need not wait for the heavy one; without a successful run it does. A command
  that names its test files and a type check go in without one, also after red runs: they are stopped at those 3 minutes,
  start again in the normal line by themselves, and stay there until a green run was short. Projects take turns, before
  priority. One at a time on the machine, two test workers, closed while less than 8 GB (or `limits.mem_floor_gb`, if
  more) of memory is free. A run that passes 8 minutes in it goes on, but the next one may start beside it, and its
  command waits in the normal line from then on.
  A run with `--max-hold` over 8 minutes says itself that it is long and stays out until a green run was short; a type
  check goes in all the same.
- `commands.gate_ready` is for a project whose gate has rules of its own about when it may start: `ak merge` asks it
  before it takes the machine's slot, and until it exits 0 the gate waits while others go past it. A gate that got the
  slot and still can't start exits 75 within a minute or two: the slot goes to the next one, the gate keeps its place
  and is asked again after 2 minutes.
- `[home] one_run_in_use_min = 15`: while somebody touched this computer's keyboard or mouse in the last 15 minutes, one
  run goes at a time in all, short ones included. Runs that already go are not stopped, and everybody keeps their place
  in the queue. Read from GNOME; where that is not possible the computer counts as in use.
- `ak slot day on` sets three rules for `ak slot run`, `ak slot day off` ends them at once, for the whole machine:
  `[home] day_run_max_min = 8`: from 08:00 to 22:00 (`day_run_hours`) a run that took longer the last time, or states
  more with --max-hold and never ran, does not start: it goes on the night list (`ak slot night`), the watcher runs it at
  night (not while the file of `commands.night_list_pause` exists), and the result is a note on its ticket. Nothing that already runs is stopped. `ak slot allow T-n --until ... --why
  ...` lets a ticket's runs start, `--full-ok "why"` one urgent repair; both are logged. `same_commit_once = 1`: a plain test
  command that was green on the same commit, with nothing unsaved, shows the old result (`--again` runs it).
  `slot_wait_max_min = 60`: a run that waited so long gives its place up (exit 125), unless its project
  had no turn in that time. A run that the short lane stopped as too long keeps its place until it had one full
  turn; it gives up when the chat that started it is gone, or after 4 hours, and its project is told.
- Everything `ak slot run` starts runs at nice 19 (inside a merge gate: at the gate's own `limits.gate_nice`).
- `[home] full_test_hours = "2-8"` runs whole test suites only at night: once per project, when something was merged,
  started by the watcher (`commands.main_check`, else `commands.gate`; on `commands.main_check_branch` when work
  collects elsewhere than main; `commands.night_run = false`: you start it yourself, each suite once). By day `ak slot run` refuses them with a line
  saying why; `--full-ok "why"` is for a rollback or a repair of something badly broken live, and is logged. A merge
  runs `commands.gate_slim`; a change on `merge.full_gate_paths` runs it too, with that area's tests from
  `merge.area_tests`, and the full gate only when no entry there covers the changed file.
- A chat never holds a worker slot just to wait for the gate: `ak merge --park` (the developer role's
  merge step) parks the ticket when the gate is busy and a detached `ak merge` waits in its place; the chat exits 7
  and retires. Green sets review with the chat's `--note`; red, a conflict, a refusal or a timeout requeues the
  ticket for a fresh chat; frozen blocks it. The merge goes through the same gate: nothing lands untested.
- The gate shares the machine politely: `limits.gate_nice` (default 10) runs the gate at a nice value with idle
  disk I/O, `limits.test_nice` (default 15) runs the pre-gate and prefixes the targeted test command shown to
  workers, so their test runs yield to gates (and while a gate runs, it pushes the builds and tests
  under worker chats, never claude, its shells or an ak process, to that nice too), `limits.nice_during_gate` pushes the other slot jobs (only the process groups `ak slot run`
  started) to at least that nice while a gate runs, `limits.gate_yields_to = ["browser"]` makes a waiting gate
  let queued browser jobs start first (at most `limits.gate_yield_max_min`), the gate command runs with
  `AK_GATE=1` so a slot its script asks for (say `ak slot run -- npm test`, a heavy one) goes ahead of every
  queued job that is not a gate's and takes that kind's next free slot (it never stops a running job), and
  `AK_GATE_WORKERS` (half the cores, at most `limits.gate_workers`, within the free memory at
  `limits.gate_worker_gb` each) so its test runner can size itself (`pytest -n "${AK_GATE_WORKERS:-2}"`),
  `AK_GATE_BASE` (the commit the tree under test was built on, so `git diff "$AK_GATE_BASE"...HEAD` names only
  the tickets this gate tests, also when it is stacked on another gate), and
  `commands.pre_gate_wait_gate_min` makes a pre-gate (say `vitest related {files} --maxWorkers=2`) wait while
  a gate is testing. A slot's command gets `AK_SLOT_KIND`, `AK_SLOT_INDEX` and `AK_SLOT_PORT_OFFSET`
  (index x `limits.slot_port_step`), so two browser lanes run their servers on different ports.
- Every `ak merge` outcome (merged, red, conflict, refused, frozen, or an error) is one line in
  `<state>/logs/merge-results.log` and a `merge_result` event, so a merge started in the background never
  ends silently.
- Worker chats start with project settings only (no personal memory) and the MCP servers the role names.
  The account's claude.ai connectors (Slack, Gmail, Calendar, Drive, Docs) come in too, as in a plain
  Claude Code session; `roles.<name>.connectors = false` starts that role with `--strict-mcp-config` and
  none. Reading through a connector is fine; sending, replying, forwarding, inviting, sharing, posting and
  calendar writes are blocked by the guard (`approvals.messages`), drafts are allowed. `ak doctor` and the
  Status tab list the connectors each running chat loaded.
- One edit outside the repo: so an unattended chat never stalls on "trust this folder", the first
  `ak launch` marks the project as trusted in the account's `.claude.json` (`launch.pretrust`, default
  on; set it to false and you answer the dialog yourself). An inherited `CLAUDE_CONFIG_DIR` outside your
  HOME is never written; only HOME's own config or the login the kit was told to use. The kit records each entry it added, and
  `ak uninstall --purge` takes those entries back out, along with ticket worktrees, `agentrykit/*`
  branches, the watcher's systemd unit file, the config and the state dir.

## What the kit never does

It never reads your Claude login token, kills nothing beyond its own processes, and has no production access. It
calls the network only for what you turn on or run: `ak self-update`, `ak board sync` and pull requests (through `git`
and `gh`), and the site watch. No personal data goes in the repo. Installed plugins run as you and may do more; the
consent screen at `ak plugin add` lists what each one asks for. Its state (board, logs, worktrees)
lives outside the repo under `$XDG_STATE_HOME/agentrykit/<project-id>/`.

## What the guard does and does not stop

Stops (each is tested): a push, tag, deploy or release by any spelling the guard can parse (quoting, `eval`,
`sh -c`, aliases, `env`, `xargs`, a git command written as an argument list in `python -c`), a commit on
`main`, a second checkout of `main`, a link into `.agentrykit/`, `.claude/`, `.git` or the owner folder,
`ak` verbs that are the owner's, a Bash call whose command is missing or not text.

Does **not** stop, so do not rely on it for these:

- **A program the chat writes and runs.** A script file, a compiled binary or a download is not read; only
  inline code (`python -c`, `node -e`, ...) is looked at, and only for the kit's files and a few spellings of
  `git push`. Code that builds the command from pieces (`"pu" + "sh"`) is not caught.
- **Copying into protected folders.** Writes to Claude settings, the kit config and ticket files are refused
  for editors, `sed -i`, redirects and links; `cp`, `mv`, `rsync`, `tar` and `git apply` into the ticket
  folder are not all caught. The approvals are safe anyway (read from the owner's copy), the tickets are not.
- **Working files in the main checkout** (see Isolation).
- **Another Unix user**, unless the machine runs the strict tier: guard only and contained chats run as you, and nothing in the guard is a permission boundary.
- **Your own Claude session.** The hook applies only to the kit's chats.

## What it cannot do for you

In guard only and contained, the guard matches commands; it is a seatbelt, not a sandbox. A determined chat could write a script that
does something the patterns miss. Keep secrets out of the repo and out of the agent's environment, give
the machine no production credentials, and review what lands on `main`.

The owner's page key, signing key and decision history live in `$XDG_STATE_HOME/agentrykit/_owner/`. The
guard keeps every chat out of that folder (the top chat included) and refuses `ak home web --open` from a
chat. In guard only and contained, chats run as the same Unix user as you, so file permissions do not stop them (in strict they do): the signature on your
decisions holds only while the guard keeps them out of `_owner/`. A chat that got round the guard could
read the signing key and forge an answer.

Two of these are open to **any** chat, workers included, unless the machine runs the strict tier: `ak trust`
(approves the gate and the other commands in this repo's config) and `ak merge --accept-main` (accepts commits made
on `main` outside the gate; forward moves only). They are not blocked, only recorded: who, what and the reason go to the
log, the channel and "Accepted for you" in the task pane. Read that list. A chat could change the gate command and
approve it; only strict refuses that.

The other owner's verbs check for you themselves, not only through the guard: `ak answer`, `ak review`,
`ak home web --rotate-key/--rotate-sign-key/--lan/--local`, the guard-loosening keys in `ak config` and
`ak profile`, `ak take`, `ak board set --status done` (a reviewer, the top chat or you), `ak projects act`
and `ak projects remove` (main or you). Each looks for a chat in its own environment and in every process
above it, so `env -u AGENTRYKIT_ROLE ak answer …` from a chat is still refused; the owner's verbs also want a
terminal on stdin and stdout. The top chat's outbox types a line that claims to be you only when your
signing key signed it. The limit is the same as above: a process that leaves the chat's process tree with a
scrubbed environment and a fresh terminal is not seen, and only a separate Unix user for chats closes that: the strict tier.
