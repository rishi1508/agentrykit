# Configuration

Everything AgentryKit does comes from `.agentrykit/config.toml` in your repo. It stays on your laptop
(never committed; `ak init` puts `.agentrykit/` in `.git/info/exclude`). What the team shares goes in
`AGENTRYKIT.md` at the repo root, written by `ak share`: the project, commands, models, roles and rules,
never your limits, login or profile. A teammate's `ak init` reads it.

```bash
ak config show                 # the whole file, defaults filled in
ak config get limits.max_chats
ak config set limits.max_chats 3
ak roles enable qa                 # enables a role: writes [roles.qa] with its defaults
ak roles disable qa                # removes [roles.qa] (warns about its open tickets; not the lead)
ak config unset commands.deploy    # back to the default
ak config keys                     # every key with its help line
ak config validate                 # type, range and choice checks; init and doctor run it too
```

**Roles.** One `[roles.<name>]` table per enabled role. `ak init` writes the roles you picked;
`ak roles enable <role>` / `ak roles disable <role>` add or remove a table later, and dispatch and the
watcher re-read the file every tick, so no restart. Your usual roles live in the profile as
`roles.enabled` (`ak profile set roles.enabled lead,developer,qa`), the next project's default.

Re-running `ak init` keeps your values (it only fills what is missing). A key you never set takes the
default below. Missing tables are fine.

**Placeholders.** `commands.targeted_test` may contain `{files}`; roles see the command with the paths
they changed. Role briefs (`.agentrykit/roles/*.md`) use `{{project}}`, `{{owner}}`, `{{main_branch}}`,
`{{targeted_test}}`, `{{release}}`, `{{deploy}}`, `{{approvals}}`, `{{subagents}}`, `{{model}}`; they are
filled from this file when a chat starts, so a config change reaches every role without editing them.

**Empty means off.** An empty `commands.release` or `commands.deploy` means no role may release or
deploy. An empty `commands.gate` means `ak merge` refuses ("no gate configured"): nothing lands until you set one.

**What is not in this file.** Three things the owner decides are kept outside the repo, in
`$XDG_STATE_HOME/agentrykit/_owner/`, because a file in the repo is a file a chat could change:

- *The safety tier.* Whether chats run as a second Unix user (strict) is a fact about the machine, not about
  one project, so it has no key: `ak strict on` writes `_owner/safety.json` (the tier and your uid), and
  `ak strict off` removes it. It counts only if it belongs to the uid it names and the agent user really
  exists, so a chat cannot switch it. Without it, `launch.sandbox` picks contained (`auto`, the default,
  or `worktree`) or guard only (`off`); `ak doctor` and `ak strict status` say which one runs
  ([SAFETY](SAFETY.md#the-three-tiers)). In strict, the Claude config dir shared with the agents is
  `claude.config_dir` (else `$CLAUDE_CONFIG_DIR`, else `~/.claude`): change it, then run
  `ak strict setup --fix`.

- *Your approvals.* `ak config set approvals.<key> false` typed in your own terminal also writes your own
  copy there. The guard and `ak merge` count an approval as off only when both your copy and this file say
  so, so a commit, a `sed` or a link into `.agentrykit/` can make the repo file stricter, never looser. A
  loosening that is only in the repo file is ignored until you set it once with `ak config set`
  (`ak doctor` lists them).
- *Where main is.* After each merge the gate records the commit it left `main` on. `ak merge` refuses when
  `main` is anywhere else (a commit made by hand, outside the gate) until someone looks and runs
  `ak merge --accept-main`. `ak doctor` shows it as "main branch". Both of these are logged and listed under
  "Accepted for you" in the task pane until you run `ak merge --accept-main` yourself:
  - *A sync from the shared remote* is accepted by itself (`merge.auto_accept_remote`, on by default) when it
    is a fast-forward, every new commit is already on `merge.remote`, none is by this project's git user
    unless the gate landed it, and none touches a protected path. `ak merge --sync-remote` does the sync:
    fetch, then fast-forward `main` (merge commits kept, never a rebase), refused without any change when it
    is not a fast-forward.
  - *A chat may run `ak merge --accept-main` too*, any chat, for a forward move only; each use also posts one line
    on the channel. In the strict tier only you can ([SAFETY](SAFETY.md#what-it-cannot-do-for-you)).

None of these has a key in this file.

**Format versions.** `[kit] config_version` says which format the file is in. A newer kit still reads
an older file (old names are mapped in memory, and `validate`/`doctor` warn); `ak config migrate`
rewrites it in the current format and keeps the old one as `config.toml.v<n>.bak` (`--dry-run` lists the
changes). A file newer than the kit is refused with "run `ak self-update`". `ak doctor` shows the kit's
version, commit, upstream and the format it writes.

### Shared board for a team

The board is local (one file per ticket under the state dir). For a team, mirror it to GitHub Issues:

```bash
ak config set board.shared github
ak config set board.github_repo acme/acme-app   # optional; empty = gh's default for the repo
ak board sync --dry-run                         # what would change (gh only reads)
ak board sync
ak config set board.sync_minutes 10             # optional: the watcher syncs every 10 minutes
```

- **One list, one id space.** Each ticket has one issue, titled `T-n: <title>`, labelled `ak`,
  `ak:<status>` and `ak:<role>`, and one home board: the machine that works on it. Sync pulls the team's
  tickets into your board under the same `T-n`; they are shown there, never queued or started. A local
  ticket whose id is already taken on the shared board gets the next free id (with a note).
- **`ak take T-n`** moves a ticket to your machine and your name; no agent is started on it and dispatch
  never requeues it. `ak release T-n` puts it back in the queue. (Both work without a shared board too.)
- **One way per ticket.** The home board writes the issue's title, its `ak` labels and the block under
  the marker line. Text you write above that block on GitHub is kept. A title changed on GitHub is put back
  and the ticket gets a note saying so; rename with `ak board set T-n --title`. Closing an issue marks the
  ticket done.
- **Private by default.** The issue gets the title, status, role and priority. Scope, details, the
  checkpoint and the owner's name are posted only with `ak config set board.post_details true`. Notes never
  leave the machine.
- **Issues filed on GitHub wait for the owner.** Sync reads only issues written by you or by a login in
  `board.import_authors`; others are skipped and logged. An accepted issue becomes a `blocked` ticket in
  the owner's queue, role developer whatever its labels say, with hidden HTML comments removed and the text
  marked as an outside request. Nothing starts until the owner runs `ak board requeue T-n` (or `ak answer T-n`) from their own terminal: the board itself refuses requeue, take, claim or a status change to queued or in-progress from a chat.
- **No duplicates.** An issue is found by its marker before one is created, and the state file is saved
  after every issue, so a lost `<state>/board/shared.json` or a failure partway repairs itself.
- It needs `gh`, signed in by you (`gh auth login`). AgentryKit never stores a token; every call goes
  through `gh`.
- **Experimental.** Off unless you turn it on. Sharing between several machines (pulled tickets,
  `ak take` across machines) is tested against a stand-in `gh` only, not yet on a live team repo.

A full file at the defaults: [`agentrykit/templates/config.example.toml`](../agentrykit/templates/config.example.toml).

**Spend and tools.** `budget.daily_usd_max` is a hard stop: no new chat once today's estimated spend
reaches it (running chats finish). It is off by default (0); set it before you leave a team alone overnight, so a chat
that keeps dying cannot spend all night unseen. `budget.pace_target_pct` is the softer line the lead is told
about first. `launch.auto_grant_tools` lists tools a worker gets at once when it asks for one outside its
lean list (`ak tools ask`); anything else waits for `ak tools grant|deny`. See [TOKENS](TOKENS.md).

**The top chat and the lead are fully capable.** Slash commands are on in every chat (`launch.slash_commands`,
~4k tokens; `roles.<name>.slash_commands = false` turns them off for one role). The assistant and the lead get
Claude's full tool set (unless their role sets `tools`) and the account's connectors (unless `connectors = false`);
browser work goes through Ardia, each chat in its own session. They may edit the kit's own code, the guard and this file
(`guard.edit_kit_roles`), mark tickets done, retire a stuck worker (`ak retire --ticket T-n`) and set
`approvals.settings` and `guard.*`; push, tag, release, deploy, money and messages stay yours.

### Writing `commands.gate_slim`: tests that name a changed file

A slim gate usually runs "the tests related to the changed files" (`vitest related`, `jest --findRelatedTests`,
`pytest --testmon`). Those follow the import graph only, so they miss a test that reads a source file by its
repo path, e.g. a guard test doing `read('src/views/Report.tsx')` to check its text. Add those with one fixed-string
grep per changed file, and leave a path that very many tests name (a hub file) to the related run so the gate
stays small. A script you point `gate_slim` at (`gate_slim = "scripts/gate-slim.sh {files}"`):

```bash
#!/usr/bin/env bash
set -euo pipefail
files=("$@"); pathtests=()
for f in "${files[@]}"; do
  mapfile -t hit < <(grep -rlF -e "$f" tests --include='*.test.ts' --include='*.test.tsx' | sort)
  if [ ${#hit[@]} -le "${SLIM_PATH_SCAN_MAX:-30}" ]; then pathtests+=("${hit[@]}")
  else echo "path scan: $f named by ${#hit[@]} tests, skipped (cap)"; fi
done
mapfile -t pathtests < <(printf '%s\n' "${pathtests[@]}" | grep . | sort -u)
echo "path scan: ${#pathtests[@]} extra test file(s) that name a changed path"
npx vitest related "${files[@]}" "${pathtests[@]}" --run --passWithNoTests
```

`SLIM_PATH_SCAN_MAX` (default 30) is the cap; the count line shows in the gate log what the scan added. Change the
test globs and the runner to the project's own (`tests/**/test_*.py` with `pytest`, and so on).

### Writing `commands.gate_bisect`: a red train's halves rerun only what failed

When a train's gate is red, `ak merge` splits it in two and gates each half. Without `gate_bisect` each half
runs the train's gate again (a 57-minute gate then costs 57 minutes a half). With it, each half runs
`gate_bisect` with `{files}` = the tests the red log names as failed (pytest `FAILED`/`ERROR` lines, so run
pytest with `-rf`; vitest/jest `FAIL` lines) plus the test files the half's own tickets changed. A failed test
whose file only the other half adds is left out. A red log naming no failed test (a build or lint failure), or
nothing left to name, runs the train's gate in that half. Example: `gate_bisect = "pytest -q -rf {files}"`. The flake
re-run (`merge.flake_reruns`) still comes first: only a set that is red again is split.

## Every key

<!-- generated:start (tools/gen_docs.py) -->
### [kit]

The file's format version (written by `ak init` and `ak config migrate`)

| Key | Type | Default | Meaning |
|---|---|---|---|
| `kit.config_version` | int | `2` | Format of this file; `ak config migrate` brings an older one up to date (never edit by hand). |

### [project]

Who and what

| Key | Type | Default | Meaning |
|---|---|---|---|
| `project.name` | str | `"my-project"` | Project name, used in chat names and windows (the tmux session is named from the project key); `ak projects rename` changes it everywhere. |
| `project.ticket_key` | str | `""` | Short key in front of ticket numbers (ACME-12, like Jira); empty = from the project name. Tickets keep their number: T-12 and 12 still work here. |
| `project.main_branch` | str | `"main"` | Branch that `ak merge` lands on. |
| `project.owner` | str | `"the owner"` | How prompts refer to the person in charge (a role, never an email). |
| `project.user_type` | str | `"solo"` | solo = one developer running agents; lead = runs a team; owner = non-technical, talks only to the lead/assistant; member = joined an existing setup. One of: solo, lead, owner, member. |
| `project.stack` | str | `"other"` | Detected stack; drives the command defaults. One of: node, python, go, rust, java, other. |

### [commands]

Commands the kit runs. Empty = not available.

| Key | Type | Default | Meaning |
|---|---|---|---|
| `commands.gate` | str | `""` | Must exit 0 for `ak merge` to land; runs under the merge lock (empty = no gate). |
| `commands.gate_own_turn` | bool | `false` | The gate command takes the machine's gate slot itself (`ak slot run`) for what it runs here, so ak merge holds none meanwhile: for a gate that mostly runs elsewhere (ak cloud run). Its wait for a slot then counts in commands.gate_timeout_min. |
| `commands.gate_ready` | str | `""` | Quick check, run in the main checkout before a gate takes the machine's slot: exit 0 = the gate could start now; anything else = it waits while others go past it, and the last line it prints is shown as the reason in `ak slot status`. Asked about every 15 s, so it must reserve nothing. With it, a gate that finds it can't start after all exits 75: it gives the slot back and keeps its place (empty = off). |
| `commands.gate_timeout_min` | int | `60` | Gate is killed and the merge refused after this many minutes. |
| `commands.main_check_branch` | str | `""` | The branch the main check tests, when work collects on another one than project.main_branch, e.g. an integration branch (empty = main). |
| `commands.night_list_pause` | str | `""` | While this file exists (path from the project's folder), the project's night list (ak slot night) starts nothing: for a long run of its own that goes first. |
| `commands.night_run` | bool | `true` | With [home] full_test_hours: the watcher starts the night's full run (false = you start it yourself, with `ak slot run`). |
| `commands.full_tests` | list | `[]` | Commands that run the whole test suite but do not look like it, such as a script's name (part of the command, * allowed): `ak slot run` holds them to [home] full_test_hours. |
| `commands.gate_inputs` | list | `[]` | More files the gate reads (globs, `**` = any folders): a branch changing one lands only with the owner. Added to what the gate and setup commands name (their scripts, package.json and lock files, pyproject.toml, conftest.py, Makefile). |
| `commands.test` | str | `""` | Full test command. |
| `commands.targeted_test` | str | `""` | Run a few tests; {files} is replaced by paths (shown to roles). |
| `commands.lint` | str | `""` | Lint command. |
| `commands.build` | str | `""` | Build command (empty = none). |
| `commands.worktree_setup` | str | `""` | Run once in each new worktree (install deps, link caches). |
| `commands.release` | str | `""` | Release command. Empty = no role may release; set = lead only, on the owner's word. |
| `commands.deploy` | str | `""` | Deploy command. Empty = forbidden. |
| `commands.pre_gate_timeout_min` | int | `10` | The pre-gate check is killed and the merge refused after this many minutes. |
| `commands.pre_gate_wait_gate_min` | int | `0` | The pre-gate waits up to this many minutes while a gate is testing, so the two never compete for the CPU (0 = run at once). |
| `commands.pre_gate` | str | `""` | Fast per-ticket check before the gate; {files} = changed files (empty = targeted_test). |
| `commands.main_check` | str | `""` | Full suite run in the background on main after merges land (its own checkout, low priority, never in the gate slot; see main_check_every); red = an urgent post naming the tickets since the last green check and one open "main check red" board ticket (developer, P1). Exit codes: 0 = green (or, with main_check_poll, started: the last output line is the handle), 75 = deferred, not started now (e.g. a PROD pipeline is running): nothing recorded, never red, the next trigger tries again; 76 = deferred until main moves (trying this commit again is no use); any other = red (with main_check_poll: a start error, never red); a timeout is never red. Empty = off. |
| `commands.main_check_every` | int | `1` | The main check starts once this many merges landed since the last checked commit (1 = after every merge). |
| `commands.main_check_timeout_min` | int | `0` | The main check is stopped (or, with main_check_poll, given up) after this many minutes, as timed out, not red (0 = commands.gate_timeout_min). |
| `commands.main_check_poll` | str | `""` | Async main check (e.g. a CI pipeline): main_check then only starts the run and prints a handle (its last output line, e.g. a pipeline id) and exits 0; the watcher runs this every few minutes with {handle} filled in: exit 0 = green, 1 = red, 3 = still running, 75 = deferred (gave the run up for now, e.g. a release needs the CI runner: never red, not recorded as checked, the next trigger tries again), 76 = deferred until main moves (e.g. the pipeline was cancelled), anything else = cannot tell, e.g. the CI server is out of reach (retried, never red; that time does not count towards the timeout). A `commit: <sha>` output line (start or poll) names the commit the run really ran on; its result then names that commit. No second run starts while one is pending. Empty = main_check runs to the end itself. |
| `commands.gate_slim` | str | `""` | Smaller gate for a change that touches no merge.full_gate_paths file, protected file or gate input, e.g. a typecheck of the touched package and the affected tests; {files} = changed files (plus, opt-in, the tests naming one: merge.slim_test_dirs). A batch or train runs it only when no ticket in it touches one. Empty = every gated merge runs commands.gate. Pair it with commands.main_check so the full suite still runs after merges. |
| `commands.gate_rerun` | str | `""` | Re-runs only the tests a red batch's gate named as failed (pytest's FAILED/ERROR path::name lines), on the same merged tree; {tests} = those test ids. Empty = commands.targeted_test with {files}, when it has {files} (see merge.flake_reruns). |
| `commands.gate_bisect` | str | `""` | Opt-in, for a train's bisect: once a train's gate is red, each half runs this instead of the gate; {files} = the tests the red log names as failed (pytest FAILED/ERROR lines, vitest/jest FAIL lines) plus the test files the half's own tickets changed, e.g. `pytest -q {files}`. A red log naming no failed test runs the train's gate in the halves. Empty = halves run the train's gate. |
| `commands.pre_merge` | str | `""` | Run just before a merge takes the gate slot, e.g. a post to the team channel; {ticket} and {branch} are filled in. A failure is logged, it does not block. |
| `commands.gate_verified` | str | `""` | Set by `ak init` when the gate is not checked (skipped (..)); older inits wrote pass <n>s or fail. The background check's result is in the state dir; `ak doctor` shows it. |

### [models]

Model + effort defaults (a ticket's model overrides its role's)

| Key | Type | Default | Meaning |
|---|---|---|---|
| `models.default` | str | `"opus"` | Model for every role unless the role or ticket overrides it. |
| `models.effort` | str | `"medium"` | Reasoning effort for every role unless overridden. One of: low, medium, high, xhigh, max. |
| `models.clear_ticket_model` | str | `"sonnet"` | Model the lead may set on small, clear, already-planned tickets. |
| `models.clear_ticket_effort` | str | `"high"` | Effort for those clear tickets. One of: low, medium, high, xhigh, max. |
| `models.subagent_model` | str | `"opus"` | Model sub-agents must use. |
| `models.subagent_effort` | str | `"medium"` | Effort sub-agents must use. One of: low, medium, high, xhigh, max. |

### [roles.<name>]

One table per enabled role
Role defaults that differ: `lead` kind = "solo", autocompact = "300k"; `assistant` kind = "solo", autocompact = "300k"; `developer` cap = 2, merges = true.

| Key | Type | Default | Meaning |
|---|---|---|---|
| `roles.<name>.kind` | str | `"team"` | solo = one long-lived chat; team = a fresh chat per ticket. One of: solo, team. |
| `roles.<name>.model` | str | `""` | Model (empty = models.default). |
| `roles.<name>.effort` | str | `""` | Effort (empty = models.effort). One of: "", low, medium, high, xhigh, max. |
| `roles.<name>.cap` | int | `1` | Max chats of this role at once. |
| `roles.<name>.autocompact` | str | `"150k"` | Auto-compact limit. The chat compacts about 32k earlier: 150k at 118k, 230k at 198k, 300k at 268k (allowed: 100k to 400k). |
| `roles.<name>.mcp` | list | `[]` | Extra MCP servers for this role (on top of mcp.default). |
| `roles.<name>.skills` | list | `[]` | Skills this role uses (slash commands stay on for it whatever launch.slash_commands says). |
| `roles.<name>.slash_commands` | bool | `true` | Slash commands and the skills list in this role's chats (false = off, ~4k tokens saved). |
| `roles.<name>.merges` | bool | `false` | Lands its own work with `ak merge` (counts toward the review backlog rule). |
| `roles.<name>.tools` | strlist | `""` | Tools for this role, comma-separated or a list (empty = launch.tools). |
| `roles.<name>.connectors` | bool | `true` | The login's claude.ai connectors (Slack, Gmail, Calendar, Drive, Docs) reach this role's chats; false = only its own MCP servers. Sending through them stays an owner approval (approvals.messages). |

### [limits]

Machine limits (set from your cores/RAM by `ak init`)

| Key | Type | Default | Meaning |
|---|---|---|---|
| `limits.max_chats` | int | `16` | All chats of this project together, all roles (the machine-wide cap is the registry's [home] max_chats, default 16). A ceiling, not the throttle: usage pacing (capacity.machine_slots to home.pace_target_pct) and machine safety (mem_floor_gb, heavy and browser slots, load-aware waits) decide how many run. |
| `limits.mem_floor_gb` | float | `4.0` | No new chat or heavy job below this much free RAM. |
| `limits.heavy_slots` | int | `1` | Heavy jobs (tests, builds) that may run at once. |
| `limits.heavy_max_hold_min` | int | `90` | A heavy slot held longer than this is reported. |
| `limits.idle_minutes_worker` | int | `20` | Retire a worker chat idle this long (0 = never). |
| `limits.idle_minutes_lead` | int | `0` | Retire the lead chat idle this long (0 = never). |
| `limits.subagents_per_ticket` | int | `3` | Sub-agents a worker may start per ticket. |
| `limits.review_backlog_max` | int | `6` | No new ticket for a merging role while this many sit in review (0 = off). |
| `limits.max_restarts` | int | `3` | A ticket requeued this often goes blocked for the lead. |
| `limits.plugin_cap_bonus_max` | int | `0` | Most extra chats a plugin's cap bonus may add, overall and per role (0 = none). |
| `limits.attachment_mb` | int | `20` | Largest file `ak board attach` takes, in MB (at most 10 files per ticket). |
| `limits.browser_slots` | int | `1` | Browser jobs that may run at once (was limits.slots_browser, which nothing read). |
| `limits.gate_slots` | int | `1` | Merge gates of this project that may run at once. A second one starts only with the heavy-job floor free (limits.mem_floor_gb, or mem_floor_next_gb if higher) and gates on top of the commit the first is testing; it lands right after it, or gates again if that one did not land. [home] max_gates still caps the machine. |
| `limits.gate_max_hold_min` | int | `90` | A gate slot held longer than this is reported and stopped. |
| `limits.browser_max_hold_min` | int | `45` | A browser slot held longer than this is reported and stopped. |
| `limits.emulator_slots` | int | `1` | Emulator or device jobs that may run at once. |
| `limits.emulator_max_hold_min` | int | `30` | An emulator slot held longer than this is warned, then stopped. |
| `limits.kind_exclusions` | list | `[]` | Slot kinds that never run side by side, as "a+b" pairs (e.g. ["gate+browser", "browser+emulator"]); kinds: gate, heavy, browser, emulator. |
| `limits.mem_floor_kinds` | list | `["heavy"]` | Slot kinds that wait for limits.mem_floor_gb free RAM. |
| `limits.mem_floor_next_gb` | float | `0.0` | Free RAM a floored job needs when another floored job already runs (0 = same as limits.mem_floor_gb). |
| `limits.hold_grace_min` | int | `0` | Minutes between the over-hold warning and the stop (0 = stop at once); `ak slot spare <pid>` keeps a job from being stopped. |
| `limits.gate_yields_to` | list | `[]` | Slot kinds a waiting gate lets start first while they are queued (e.g. ["browser"]: one gate, then the browser queue drains, then the next gate). |
| `limits.gate_yield_max_min` | int | `60` | Longest a gate waits for limits.gate_yields_to jobs to start. |
| `limits.slot_port_step` | int | `0` | Port offset between slot lanes: a job in slot i gets AK_SLOT_PORT_OFFSET = i x this (with AK_SLOT_KIND, AK_SLOT_INDEX), so parallel browser jobs use their own ports. |
| `limits.gate_nice` | int | `10` | The gate runs at this nice value with idle-class disk I/O, so the desktop and the chats stay responsive (0 = off; 19 = lowest: a gate at 19 waits for every other job and can run 2x slower on a busy machine). |
| `limits.test_nice` | int | `15` | Workers' own test runs yield to gates: the pre-gate runs at this nice value, and the targeted test command shown to the roles is prefixed with `nice -n <this>` unless it already starts with nice; while a gate runs, workers' own builds and tests are pushed to it (0 = off). |
| `limits.gate_workers` | int | `4` | Most test workers a gate is told to use: the gate command gets AK_GATE_WORKERS = half the cores, at most this, and no more than the free memory holds at limits.gate_worker_gb each (at least 1; 2 when memory is unknown); a gate script reads it, e.g. pytest -n "${AK_GATE_WORKERS:-2}". |
| `limits.gate_worker_gb` | float | `2.0` | Free RAM (GB) each gate test worker needs, for AK_GATE_WORKERS. |
| `limits.nice_during_gate` | int | `0` | While a gate runs, other slot jobs (heavy, browser, emulator) are pushed to at least this nice value so the gate gets the CPU (0 = off; never lowered back). |
| `limits.throughput_cap` | bool | `true` | Start no more gated chats than the gate can merge (from its merge rate). |
| `limits.gate_merges_per_hour` | float | `0.0` | Merges the gate lands per hour, for throughput_cap (0 = measured from recent merges). |

### [budget]

Token budget; `ak doctor` enforces it

| Key | Type | Default | Meaning |
|---|---|---|---|
| `budget.pace_target_pct` | int | `80` | Aim to use at most this % of each usage window. |
| `budget.daily_usd_max` | float | `0.0` | Opt-in hard stop: no new chats once today's estimated spend reaches this many USD (running chats finish; 0 = no cap, the default). |
| `budget.start_tokens_max` | int | `40000` | Max estimated context of a worker's first call (doctor fails above). |
| `budget.after_brief_tokens_max` | int | `55000` | Max context after reading ticket + brief. |
| `budget.role_template_tokens_max` | int | `1000` | Max size of one role template. |
| `budget.brief_tokens_max` | int | `2000` | Max size of one role brief. |
| `budget.rules_tokens_max` | int | `1500` | Max size of rules.md. |
| `budget.imported_brief_tokens_max` | int | `0` | Imported role briefs (ak roles import) above this many tokens get a doctor warning, never a failure (0 = no limit). |
| `budget.claude_floor_tokens` | int | `15000` | Claude Code's own start floor (system prompt + tools; measured ~13k first call with the kit's lean tools + margin), used by doctor's estimate; re-measure with `ak doctor --probe`. |

### [capacity]

Where the login's usage comes from when no plugin reports it (the machine budget)

| Key | Type | Default | Meaning |
|---|---|---|---|
| `capacity.usage_command` | str | `""` | Command printing usage JSON {windows: [{name, used_pct, resets_at, burn_pct_per_h}]} (empty = none). |
| `capacity.window_tokens` | table | `{  }` | Tokens one usage window holds, {"5h" = n, "7d" = n}, to estimate usage from transcripts (empty = no estimate). |

### [approvals]

true = needs the owner's explicit OK

| Key | Type | Default | Meaning |
|---|---|---|---|
| `approvals.push` | bool | `true` | Needs the owner's explicit OK: push. |
| `approvals.tag` | bool | `true` | Needs the owner's explicit OK: tag. |
| `approvals.deploy` | bool | `true` | Needs the owner's explicit OK: deploy. |
| `approvals.money` | bool | `true` | Needs the owner's explicit OK: money. |
| `approvals.messages` | bool | `true` | Needs the owner's explicit OK: messages. |
| `approvals.settings` | bool | `true` | Needs the owner's explicit OK: settings. |
| `approvals.release` | bool | `true` | Needs the owner's explicit OK: release. |
| `approvals.delete_data` | bool | `true` | Needs the owner's explicit OK: delete data. |

### [lead]

The top chat (the assistant, or the lead): notify and digest

| Key | Type | Default | Meaning |
|---|---|---|---|
| `lead.mode` | str | `"chat"` | chat = a lead chat triages and reviews; none = you review with `ak board list --status review`. One of: chat, none. |
| `lead.notify` | str | `"auto"` | How the watcher reaches the top chat: auto = its tmux pane, else <state>/watch/outbox.md; tmux = lead.tmux_target; command = lead.command; outbox = file only. One of: auto, tmux, command, outbox. |
| `lead.tmux_target` | str | `""` | tmux pane for lead.notify = tmux (empty = the cockpit's top pane). |
| `lead.command` | str | `""` | Shell command for lead.notify = command; {line} is the message (a command you must approve once with `ak trust`). |
| `lead.digest_minutes` | int | `15` | Wake the lead at most once per this window. |
| `lead.idle_close_min` | int | `20` | The machine ticker closes an idle top chat after this many minutes (no transcript bytes, board notes, waiting messages or workers; 0 = never). |

### [claude]

The Claude login the chats run on

| Key | Type | Default | Meaning |
|---|---|---|---|
| `claude.config_dir` | str | `""` | The Claude config dir the agents' chats run on, e.g. ~/.claude; `ak setup` asks and writes it to your profile (empty = no chat starts: the kit never picks a login by itself). |

### [usage]

How often the login's usage limits are read again

| Key | Type | Default | Meaning |
|---|---|---|---|
| `usage.read_every_min` | int | `12` | Re-read /usage (5 hours + week, with resets) this often, from the watcher and Home's ticker (0 = off: only the Status tab reads). |
| `usage.retry_min` | int | `15` | After a failed or refused read (busy page, no %), try again no sooner than this. |
| `usage.stale_min` | int | `30` | A reading older than this is marked stale on the Status tab and the bar, and is read again before anything is decided on it. |
| `usage.all_busy_pct` | int | `80` | Tell the top chat once when the login is at or over this % of its 5 hours, and once when it is back under (0 = off). |
| `usage.room_hold_min` | int | `5` | After that, 'has room again' is told only once the drop has held this many minutes, or a 5-hour window reset passed (0 = at once). |

### [dispatch]

When a queued ticket's chat may start

| Key | Type | Default | Meaning |
|---|---|---|---|
| `dispatch.priority_hold_min` | int | `10` | A higher-priority ticket blocked for a moment (waiting for a web sign-in, or its previous chat still closing) keeps its slot from lower-priority tickets for this many minutes after it was queued (0 = off). |
| `dispatch.browser_signins` | list | `[]` | Web sign-ins this project's --wait-browser tickets need (e.g. ["hub", "aws-sso"]): one not live holds the ticket and DMs the owner once; record one with `ak dispatch --signin SITE` (aws-sso is read from ~/.aws/sso/cache). |
| `dispatch.max_5h_pct` | int | `90` | No new chat while the login is at or over this % of its 5-hour window. |

### [schedule]

Time zone and quiet hours

| Key | Type | Default | Meaning |
|---|---|---|---|
| `schedule.timezone` | str | `"UTC"` | IANA timezone for reports and quiet hours. |
| `schedule.quiet_hours` | str | `"22:00-07:00"` | No alerts to the owner in this window, HH:MM-HH:MM (empty = none). |

### [report]

How reports read

| Key | Type | Default | Meaning |
|---|---|---|---|
| `report.style` | str | `"plain"` | plain = short sentences, no jargon; short = terse bullets; detailed = full. One of: plain, short, detailed. |
| `report.daily_cost_line` | bool | `true` | Post one $/merge and $/ticket line a day. |

### [cloud]

Heavy test jobs on Claude's cloud machines (ak cloud run)

| Key | Type | Default | Meaning |
|---|---|---|---|
| `cloud.enabled` | bool | `false` | `ak cloud run <job>` may send the committed code of this project to one of Claude's own cloud machines and run the jobs of .agentrykit/cloud.toml there. Off = it always answers 75: run it here. |
| `cloud.github_owners` | list | `[]` | GitHub accounts whose code may go there. Every git remote of the repository must be github.com/<one of them>; any other git host is always refused, and none too unless cloud.own_root fits. |
| `cloud.own_root` | str | `""` | For a repository without any git remote: the full id of its first commit (`git rev-list --max-parents=0 HEAD`). Its code may go there only when its whole history grew from that one commit; with a remote this is not looked at (empty = no remote is refused). |
| `cloud.max_runs` | int | `2` | Cloud runs of this project at once. |
| `cloud.max_week_pct` | int | `85` | No cloud run once the login's weekly limit is this used: a cloud run uses the same limits. |
| `cloud.max_five_pct` | int | `85` | The same for the 5-hour limit. |

### [merge]

`ak merge` behaviour

| Key | Type | Default | Meaning |
|---|---|---|---|
| `merge.push` | bool | `false` | Push main after a merge (also needs approvals.push = false). |
| `merge.remote` | str | `"origin"` | Remote for merge.push, for the ticket branch in PR mode, and the shared remote that `ak merge --sync-remote` and merge.auto_accept_remote compare main with. |
| `merge.auto_accept_remote` | bool | `true` | Accept main by itself when it moved only by a sync from merge.remote: a fast-forward, every commit already on the remote, none by the local git user that no gate tested, no protected path. Logged (main_synced) and shown under "Accepted for you"; off = the owner accepts every move. |
| `merge.mode` | str | `"local"` | local = fast-forward main after the gate; pr = push the ticket branch and open a GitHub PR with gh instead (needs approvals.push = false). One of: local, pr. |
| `merge.train_max` | int | `8` | Most tickets one `ak merge --train` takes (more is refused). |
| `merge.bisect` | bool | `true` | When a train's gate fails, bisect to find the ticket that broke it and land the rest. |
| `merge.flake_reruns` | int | `1` | On a red train or batch, re-run only the failed tests (at most 5, by commands.gate_rerun) this many times on the same merged tree first: every run green = a flake, the set lands and the flake goes on a "flaky test" board ticket (developer, P2); red again = bisect as before. 0 = bisect at once. |
| `merge.batch` | bool | `true` | When ak merge gets the gate slot, it also takes the other ak merge waiters of this project queued behind it and gates them together as a train (bisect on red); each waiter exits with its own ticket's result. |
| `merge.batch_max` | int | `0` | Most tickets in one such batch, the slot holder's own included; 0 = no cap, every queued merge (1 = no batching). |
| `merge.timeout_cooloff_min` | int | `30` | A ticket whose gate timed out stays out of other tickets' batches this long, and its own merge gates it alone meanwhile (0 = off). |
| `merge.fast_lane_paths` | list | `["docs/**", "*.md"]` | A branch whose every changed file matches these globs (`**` = any folders, `*` stays in one name, so *.md is the top folder only) lands without the gate and without queueing behind gate runs; still rebased, conflict- and owner-checked; protected files and gate inputs never take it. Add e.g. evals/**; [] turns it off. |
| `merge.full_gate_paths` | list | `["**/migrations/**", "**/schema*", "**/auth/**", "**/permissions/**", "**/terraform/**", "**/infra/**", "**/*.tf"]` | Risky paths: a merge changing one runs the full commands.gate even when commands.gate_slim is set (same globs as fast_lane_paths; protected files and gate inputs always count). Add the project's shared libraries. |
| `merge.area_tests` | list | `[]` | With [home] full_test_hours: the own tests of a risky area, as "glob => test glob" (more test globs after commas). A change on merge.full_gate_paths whose files all match one runs commands.gate_slim plus these tests instead of the full gate. |
| `merge.slim_test_dirs` | list | `[]` | Opt-in: commands.gate_slim's {files} also names the tracked files under these folders (e.g. ["tests"]) whose text contains a changed file's path as a string (grep -lF) or import a changed Python module (src/a/b.py: a.b), so the tests that name or import a changed file run too. [] = off. |
| `merge.slim_test_cap` | int | `30` | With merge.slim_test_dirs: a changed path named by more than this many files adds none of them (too common to pick tests by). |
| `merge.rebase_retries` | int | `2` | If main moves while the gate runs, rebase and gate again this many times. A move whose commits touch only fast-lane paths or none of the ticket's (train's) files lands on the green run without another; one that touches them re-runs only the tests of what landed (commands.gate_slim on its paths, else the tests naming them), a full gate only for a risky path. |

### [launch]

How chats start

| Key | Type | Default | Meaning |
|---|---|---|---|
| `launch.permission_mode` | str | `"bypass-with-guard"` | bypass-with-guard = unattended, guard hook required; acceptEdits = safer, may stall on prompts. One of: bypass-with-guard, acceptEdits, default. |
| `launch.strict_mcp` | bool | `true` | A role with connectors = false gets only its own MCP servers (--strict-mcp-config); the role's servers always load. |
| `launch.output_limit` | int | `10000` | Worker chats see a shell output longer than this many characters shortened: its beginning and end, and where the full text lies. Diffs stay whole for sub-agents and review tickets. 0 = never shortened. |
| `launch.slash_commands` | bool | `true` | Slash commands and the skills list in every chat (~4k tokens of context); false = off for all, or roles.<r>.slash_commands = false for one role. |
| `launch.chrome_roles` | list | `[]` | No longer used: no chat starts with --chrome; browser work goes through Ardia. Kept so configs that still list it stay valid. |
| `launch.setting_sources` | str | `"project"` | Settings sources for worker chats (project = no personal memory). Without "project" (e.g. user,local) every chat, top and 47 mode too, skips the repo's .claude/settings.json: for a repo whose file is not for the dev chats. |
| `launch.worker_plugins_off` | list | `[]` | Claude Code plugins left out of worker chats, e.g. ["vercel@claude-plugins-official"]: each one's skills and start text take room in every chat. Your own settings and other chats keep them. |
| `launch.mode47` | bool | `false` | 47 mode: no guardrails. Every chat gets all tools, your own settings, connectors, no sandbox, no idle close, and the guard allows everything. The assistant or lead chat meets no kit blocker: every owner verb is theirs (ak answer, review, merge --accept-main/--train, trust, strict, any setting or profile key, approvals included), each use logged; workers and reviewers keep every limit. Turning 47 mode off is allowed; only the owner turns it on, in their own terminal (also: `ak --47` for one run, `ak profile set launch.mode47 true` for every project). |
| `launch.tools` | str | `"Bash,Read,Edit,Write,Glob,Grep,Agent,ToolSearch,WebFetch,WebSearch,TodoWrite"` | Tools a chat gets, comma-separated (all = Claude's full set); roles.<r>.tools overrides. |
| `launch.auto_grant_tools` | list | `[]` | Tools a worker gets at once when it asks (`ak tools ask`); others wait for the lead. ["*"] = any. |
| `launch.sandbox` | str | `"auto"` | auto = run each chat's shell commands in Claude Code's OS sandbox wherever it works (bubblewrap on Linux, Seatbelt on macOS): no reads of the owner's state or credentials, writes only to its own worktree, its git branch and the kit's state; worktree = always, a chat refuses to start without it; off = the guard hook only. One of: auto, worktree, off. |
| `launch.sandbox_domains` | list | `[]` | With the sandbox on: the only domains shell commands may reach (e.g. ["github.com", "pypi.org"]); empty = Claude Code's own network rules. |
| `launch.pretrust` | bool | `true` | Mark the project trusted in the config dir's .claude.json so a chat never stops on the trust prompt. |
| `launch.headless` | bool | `false` | Run worker chats without tmux (claude -p, output in the state dir's logs/workers; ak attach follows one); also on with ak up --headless or when tmux is missing. |
| `launch.resume_chats` | bool | `true` | A solo role keeps one chat, and a requeued ticket's worker resumes its old chat; one that can't be resumed starts fresh and is told where the old transcript is. |

### [guard]

The PreToolUse guard hook

| Key | Type | Default | Meaning |
|---|---|---|---|
| `guard.extra_deny` | list | `[]` | Extra regexes the guard hook denies. |
| `guard.trusted_roles` | list | `["assistant", "lead"]` | Roles the guard holds only to its hard blocks: push, tag, release, deploy, money and messages approvals; main moved outside ak merge; rm -r of /, ~, the repo or a checkout; secrets (docs/SAFETY.md). |
| `guard.edit_kit_roles` | list | `["assistant", "lead"]` | Roles whose chats may edit the kit's own code, the guard and .agentrykit/config.toml (a worker may still edit them inside its own AgentryKit worktree). |
| `guard.force_push_refs` | list | `[]` | Scratch branches a chat may force-push or delete (git push --force, --force-with-lease, +ref, --delete, :ref), even in 47 mode; short names or refs/heads/<name>, globs ok (e.g. ["main-check"]). Every other force push is blocked: it can destroy merged work on a shared branch. |
| `guard.lead_releases` | bool | `false` | A worker chat (any role but guard.trusted_roles and the main chat) may push only main and may not start, retry, play or cancel CI pipelines or jobs (glab, gh, the GitLab/GitHub API, CI connector tools), even in 47 mode; each attempt is logged (guard.release_blocked) and told to the top chat. For projects whose rules keep releases for the lead. |
| `guard.heavy_queue` | bool | `true` | Refuse a heavy test or build run (guard.heavy_words) that a chat starts outside ak slot run, with the corrected line to copy, even in 47 mode. A few named test files, --help/--list and jobs already inside a slot or the gate pass. |
| `guard.heavy_words` | list | `["vitest", "gradle", "playwright", "pytest"]` | The programs guard.heavy_queue counts as heavy, also through npm/pnpm/yarn scripts, npx and python -m; another name (e.g. "jest") is heavy unless it names a few test files. "vite" means vite build only; "tsc" any check of a whole project; "blender" a run with -b; a script of your own goes by its file name ("render.py"). |
| `guard.pause_file` | str | `""` | While this file exists (path from the project's folder), guard.heavy_queue also refuses heavy runs that name only a few files: the project's own pause. |
| `guard.heavy_hint` | str | `""` | The command chats of this project use for a heavy run, e.g. your own wrapper round ak slot run; guard.heavy_queue's refusal then names it instead of the corrected line. |
| `guard.extra_allow_paths` | list | `[]` | Extra folders a chat may write to outside its worktree (a leading ~ is expanded). |

### [channel]

The team's message log (ak channel; the cockpit's m key; the web page's /c/<project>)

| Key | Type | Default | Meaning |
|---|---|---|---|
| `channel.enabled` | bool | `false` | Team message log with @mentions (ak channel, the cockpit's m key): posting, and a post that @mentions a role wakes the top chat through the watcher's digest. |

### [worktree]

Git worktrees, one per ticket

| Key | Type | Default | Meaning |
|---|---|---|---|
| `worktree.dir` | str | `""` | Where worktrees go (empty = <repo>/./<repo name>-wt). |
| `worktree.prune_idle_hours` | int | `24` | `ak wt prune` removes worktrees idle this long. |

### [watch]

The one watcher process

| Key | Type | Default | Meaning |
|---|---|---|---|
| `watch.tick_seconds` | int | `60` | How often the watcher runs its duties. |
| `watch.no_merge_hours` | int | `6` | Alert when nothing merged for this long while tickets wait. |
| `watch.plugin_duties` | bool | `true` | Run installed plugins' background duties from the watcher. |
| `watch.housekeeping` | bool | `true` | Once an hour the watcher archives old done tickets and prunes merged, idle worktrees. |
| `watch.stuck_prompts` | bool | `true` | Tell the lead once when a chat has waited 10 minutes at any prompt. |
| `watch.idle_nudge` | bool | `true` | Type one nudge into an idle worker pane whose ticket is silent for watch.stalled_minutes (at most once an hour per ticket). |
| `watch.gate_fail_streak` | int | `2` | Alert when the gate is red this many times in a row. |
| `watch.daily_line_hour` | int | `9` | Hour of day (0-23, local) after which the watcher posts the one-line spend summary once a day (-1 = never). |
| `watch.dispatch` | bool | `true` | The watcher dispatches queued tickets each tick (false = only `ak dispatch` does). |
| `watch.quiet_gap_s` | float | `3.0` | Seconds between the two looks that must both find a chat's input line empty before the kit types into it (AGENTRYKIT_QUIET_GAP wins if set; Home uses 0.3). |
| `watch.owner_quiet_s` | int | `20` | Seconds with no key from a tmux client looking at a chat pane before the kit types a message into it (else it waits for a later tick; 0 = do not check). The input line must also be empty on two looks AGENTRYKIT_QUIET_GAP (3) s apart, and Enter goes only when the line holds exactly the kit's text. |
| `watch.stalled_minutes` | int | `30` | A worker with no board update for this long counts as stalled. |

### [watchdogs]

Memory and disk guard, renderer guard, site watch, crash recovery, idle watch, usage history

| Key | Type | Default | Meaning |
|---|---|---|---|
| `watchdogs.enabled` | bool | `true` | Run the watchdogs below from the watcher (false = none; each also has its own switch). |
| `watchdogs.mem_enabled` | bool | `true` | Memory and disk guard: post when free RAM, memory pressure or free disk is low. |
| `watchdogs.mem_every_sec` | int | `20` | Memory guard: seconds between checks. |
| `watchdogs.mem_warn_gb` | float | `8.0` | Memory guard: warn when available RAM stays under this (2 readings in a row). |
| `watchdogs.mem_crit_gb` | float | `5.0` | Memory guard: CRITICAL post under this much available RAM. |
| `watchdogs.mem_early_gb` | float | `4.0` | Memory guard: under this much available RAM, one line to the top chat of the project whose chat uses the most, naming its program (0 = off). |
| `watchdogs.mem_early_repost_min` | int | `15` | Memory guard: minutes before that line is said again (sooner when another GB is gone). |
| `watchdogs.mem_psi_some` | int | `30` | Memory guard: post when tasks stalled on memory this % of the last 10 s (PSI some). |
| `watchdogs.mem_psi_full` | int | `5` | Memory guard: post when everything stalled on memory this % of the last 10 s (PSI full). |
| `watchdogs.mem_repost_min` | int | `10` | Memory guard: minutes before the same alarm is posted again. |
| `watchdogs.mem_warn_repost_min` | int | `30` | Memory guard: minutes before the low-RAM warning is posted again. |
| `watchdogs.mem_recover_min` | int | `5` | Memory guard: minutes a GB above the warning line, with no pressure, before "back to normal". |
| `watchdogs.disk_path` | str | `"/"` | Disk guard: the filesystem to watch. |
| `watchdogs.disk_warn_gb` | int | `25` | Disk guard: warn under this many GB free. |
| `watchdogs.disk_crit_gb` | int | `8` | Disk guard: CRITICAL post under this many GB free. |
| `watchdogs.tmp_clean` | bool | `true` | Disk guard: under disk_warn_gb, remove finished chats' temp folders (/tmp/claude-<uid>/s/<id>/: idle, unused, no git, in no open ticket). |
| `watchdogs.tmp_clean_idle_h` | int | `24` | Disk guard: a chat temp folder is removed only when nothing in it changed for this many hours. |
| `watchdogs.tmp_clean_keep` | list | `[]` | Disk guard: chat temp folders never removed (full paths). |
| `watchdogs.renderer_enabled` | bool | `true` | Renderer guard: stop a test browser process that grows past renderer_gb. |
| `watchdogs.renderer_every_sec` | int | `60` | Renderer guard: seconds between checks. |
| `watchdogs.renderer_gb` | float | `6.0` | Renderer guard: RSS limit of one guarded process (GB). |
| `watchdogs.renderer_exe_dirs` | list | `["ms-playwright"]` | Renderer guard: only binaries with one of these folder names in their path (never your own browser). |
| `watchdogs.renderer_live_after` | int | `0` | Renderer guard: dry (log only) until this unix time; 0 = always dry. |
| `watchdogs.renderer_term_wait_sec` | int | `10` | Renderer guard: seconds between TERM and KILL. |
| `watchdogs.site_urls` | list | `[]` | Site watch: URLs that must answer 200; "<url> :: <text>" also needs the text, "<url> :: json:version" a JSON version (empty = off). |
| `watchdogs.site_every_min` | int | `5` | Site watch: minutes between checks. |
| `watchdogs.site_retry_sec` | int | `20` | Site watch: a failure is checked again after this many seconds. |
| `watchdogs.site_repost_min` | int | `120` | Site watch: minutes before the same failure is posted again. |
| `watchdogs.recover_enabled` | bool | `false` | Crash recovery: when no claude process runs at all, start the team once per boot. |
| `watchdogs.recover_every_min` | int | `3` | Crash recovery: minutes between checks. |
| `watchdogs.recover_command` | str | `""` | Crash recovery: the start command (empty = ak up). |
| `watchdogs.recover_after_command` | str | `""` | Crash recovery: a command run after the start (empty = none). |
| `watchdogs.recover_settle_sec` | int | `20` | Crash recovery: seconds between the start and the after command. |
| `watchdogs.recover_tries` | int | `3` | Crash recovery: tries per boot. |
| `watchdogs.recover_gap_min` | int | `9` | Crash recovery: minutes between tries. |
| `watchdogs.idle_enabled` | bool | `true` | Idle watch: post to the lead when work is stuck (queue, no merge, failed gate, idle role). |
| `watchdogs.idle_every_min` | int | `5` | Idle watch: minutes between checks. |
| `watchdogs.idle_queue_wait_min` | int | `30` | Idle watch: a slot queue's oldest job waiting this long. |
| `watchdogs.idle_hold_min` | int | `45` | Idle watch: .. while the slot's holder has held it this long (or nobody holds it). |
| `watchdogs.idle_no_merge_hours` | float | `2.0` | Idle watch: no merge this long while developer tickets are in progress or review. |
| `watchdogs.idle_gate_fail_min` | int | `10` | Idle watch: a failed gate nobody re-ran for this long. |
| `watchdogs.idle_gate_fail_max_hours` | float | `6.0` | Idle watch: .. and no older than this. |
| `watchdogs.idle_under_min` | int | `15` | Idle watch: a role with queued tickets, below its cap and not started, this long. |
| `watchdogs.idle_under_progress_min` | int | `60` | Idle watch: a role whose ticket reached review or done this recently is not reported as idle. |
| `watchdogs.idle_roles_skip` | list | `["assistant", "lead"]` | Idle watch: roles never reported as idle. |
| `watchdogs.idle_repost_min` | int | `60` | Idle watch: minutes before the same condition is posted again. |
| `watchdogs.browser_wait_min` | int | `30` | No longer used: the browser-pairing wait and its idle watch post are gone; browser work goes through Ardia. Kept so configs that still set it stay valid. |
| `watchdogs.usage_enabled` | bool | `true` | Usage history: append the login's usage windows to a log. |
| `watchdogs.usage_every_min` | int | `10` | Usage history: minutes between rows. |

### [reap]

Closing idle worker chats and orphaned queued jobs (ak reap)

| Key | Type | Default | Meaning |
|---|---|---|---|
| `reap.enabled` | bool | `false` | The watcher closes idle worker chats (requeuing their tickets) and kills orphaned heavy-queue jobs. |
| `reap.every_seconds` | int | `120` | How often the watcher reaps. |
| `reap.done_minutes` | int | `5` | Close a chat whose ticket is no longer in progress after this many idle minutes. |
| `reap.untasked_minutes` | int | `60` | Close a chat with no ticket after this many idle minutes (never while its window is on screen). |
| `reap.busy_minutes` | int | `120` | Close a chat whose ticket is in progress after this many idle minutes (waiting on a background job). |
| `reap.busy_lowmem_minutes` | int | `15` | .. or after this many when free memory is low. |
| `reap.lowmem_margin_gb` | float | `2.0` | Memory is low below limits.mem_floor_gb plus this many GB. |
| `reap.queue_files` | list | `[]` | Extra heavy-queue files (one pid per line) besides the kit's slots; a chat waiting in them is never closed. |
| `reap.hold_files` | list | `[]` | Files holding the pid that has the heavy slot (one pid per file). |
| `reap.lost_file` | str | `""` | File listing Claude config dirs whose chats were lost; their queued jobs are killed (empty = none). |
| `reap.spare_file` | str | `""` | File naming jobs never to kill: a shell line L="T-1 T-2" or one id/pid per line (empty = none). |
| `reap.spare_regex` | str | `"merge-to-main\|gate\|release-attest"` | Queued jobs whose command matches this are never orphan-killed. |
| `reap.id_env` | str | `"E2E_NAME"` | Environment variable whose value names a job's ticket. |

### [sweep]

Evidence-based board moves and the drift report (ak sweep)

| Key | Type | Default | Meaning |
|---|---|---|---|
| `sweep.enabled` | bool | `false` | The watcher moves tickets by evidence (commit on main -> review, live tag -> done) and reports board drift to the top chat. |
| `sweep.every_minutes` | int | `10` | How often the watcher sweeps the board. |
| `sweep.tag_glob` | str | `"v*"` | Release tags the sweep looks at (git tag --list pattern). |
| `sweep.live_file` | str | `""` | File holding the tag that is live in the store (empty = <state>/live-version; `ak sweep --live TAG` writes it). |
| `sweep.title_version_regex` | str | `"\\b(\\d+)\\.(\\d+)\\.(\\d+)\\b"` | A release named in a ticket title (three groups); older than live = drift. |
| `sweep.hold_regex` | str | `"keyboard\|\\blag\\b\|touch\|scroll\|reload\|swipe\|long-press\|tap target\|on (his\|her\|their\|the owner's) phone\|device"` | Titles that need a check on a real device: shipped live stays in review. |
| `sweep.hold_note` | str | `"waiting for the owner's phone check"` | The note a held ticket gets. |
| `sweep.live_label` | str | `"live"` | Wording after the tag in the done note, e.g. live on Play. |
| `sweep.skip_categories` | list | `["release"]` | Ticket categories the sweep never moves. |
| `sweep.stale_hours` | float | `3.0` | Report an in-progress ticket with no update for this long. |
| `sweep.review_hours` | float | `24.0` | Report a review ticket this old with no commit on main. |

### [tokens]

Cost estimates for `ak tokens`

| Key | Type | Default | Meaning |
|---|---|---|---|
| `tokens.prices` | table | `{  }` | USD per million tokens, {model = [in, cache_read, cache_write, out]} (empty = built-in). |

### [init]

`ak init` behaviour

| Key | Type | Default | Meaning |
|---|---|---|---|
| `init.verify_timeout_min` | int | `10` | `ak init` runs the gate once; give up after this many minutes. |

### [board]

Optional shared board for a team

| Key | Type | Default | Meaning |
|---|---|---|---|
| `board.shared` | str | `"none"` | none = this machine only; github = mirror tickets to GitHub Issues with `ak board sync` (needs gh). One of: none, github. |
| `board.github_repo` | str | `""` | owner/name of the Issues board (empty = gh's default for this repo). |
| `board.import_authors` | list | `[]` | GitHub logins whose issues `ak board sync` reads besides your own; an issue filed on GitHub still waits for the owner's OK (empty = only yours). |
| `board.post_details` | bool | `false` | Also post scope, details, the checkpoint and the owner to the issue (false = title, status, role and priority only). |
| `board.sync_minutes` | int | `0` | The watcher syncs the shared board this often (0 = only `ak board sync`). |

### [mcp]

MCP servers

| Key | Type | Default | Meaning |
|---|---|---|---|
| `mcp.default` | list | `[]` | MCP servers every role gets (names from .agentrykit/mcp.json). |

### [system]

Detected by `ak init` (informational)

| Key | Type | Default | Meaning |
|---|---|---|---|
| `system.os` | str | `""` | Detected OS (linux/macos). |
| `system.cores` | int | `0` | Detected CPU cores. |
| `system.ram_gb` | float | `0.0` | Detected RAM. |
<!-- generated:end -->
