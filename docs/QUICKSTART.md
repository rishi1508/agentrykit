# Quickstart (15 minutes)

From nothing to one ticket built, gated and merged by an agent, on your own repo.

## 0. What you need (2 min)

- Linux, macOS or Windows through WSL 2; `git` ≥ 2.38, Python ≥ 3.11; `tmux` ≥ 3.2 for the cockpit
  (optional: without it the team runs headless, see [No tmux](#no-tmux-headless-and-wsl)).
- Claude Code (`claude`), logged in. The kit runs on that one login.
- A git repo. Tests help: with none, `ak init` proposes a minimal gate (build + lint, or a smoke command).

## One task, no setup

Just want one thing done, like a normal Claude Code session, but in a worktree and behind your gate?
After installing (step 1) and `ak init --yes` (step 2):

```bash
ak do "Add a /health endpoint that returns 200 and the version"
```

It adds a ticket, starts one lean worker in its own worktree right here in this terminal (no tmux, no
lead), and when the worker exits (it runs `ak retire`, or you leave the chat) it shows the diff and asks
`Merge through the gate? [y/N]`. `y` runs your gate and fast-forwards `main` only if it passes; anything
else leaves `main` untouched (with no terminal to answer on, the answer is no: pass `--yes`). The worktree is removed when everything in it is committed; a branch that did not land is kept, and a
worktree that still holds uncommitted work is kept too (its path is printed), so nothing is lost. In a script: `ak do --yes "..."` (the gate still runs).

**No tests?** `ak init` then proposes a minimal gate: your build and lint commands, or a smoke command
that fails when the code cannot even load (for a Python project, `compileall`; for Node, `node --check` on
`main`). For any other stack with nothing to run, the gate stays empty and `ak do` refuses until you set
one: `ak config set commands.gate "..."`. The gate is your safety net: nothing reaches `main` unless it
passes, so a gate without tests only catches what does not build or lint. Add tests to it when you can
(`ak config set commands.gate "..."`).

For a backlog of tasks run in parallel and unattended, read on.

## 1. Install the kit (1 min)

```bash
git clone <agentrykit repo> ~/agentrykit
~/agentrykit/install.sh          # links `ak` and `agentrykit` into ~/.local/bin; edits nothing else
export PATH="$HOME/.local/bin:$PATH"   # only if the installer printed "add ... to your PATH" (add it to your shell profile too)
ak --version
ak setup                         # checks the tools, asks your name and your assistant's
```

Or install a wheel with pipx (the kit is not on PyPI yet; this needs network for the build tool):

```bash
git clone <agentrykit repo> ~/agentrykit && cd ~/agentrykit
pipx run build --wheel && pipx install dist/agentrykit-*.whl   # `ak` lands in ~/.local/bin, as above
```

Both ways are tested from a clean container on every release: `tools/install-test.sh` (needs docker or podman;
it uses a stand-in `claude`, no account).

Later, `ak self-update` brings the kit up to date from the place you cloned it (fast-forward only,
and only when you run it); `ak self-update --check` just says whether an update is waiting. `ak doctor`
shows the version you run.

## 2. Set up your repo (3 min)

```bash
cd ~/code/acme-app
ak init
```

Detection does the work: the stack and the gate, test, lint and setup commands come from
`package.json`, `pyproject.toml`, `go.mod`, `Makefile`, …; the chat limits from your cores and RAM.
It asks **at most two questions**, and only when it has to:

- the gate command, when detection is unsure (Enter takes the guess shown);
- which roles, the first time on this machine only: one list of every role with assistant, developer and
  reviewer already ticked. Enter accepts; type numbers or names to tick or untick (`qa ops`). Tick
  **lead** too if you want a separate team lead. `--roles lead,developer,qa` skips it. See
  [USER-TYPES](USER-TYPES.md).

That choice, with your model and approval choices, is saved as your profile
(`~/.config/agentrykit/profile.toml`, `ak profile show`), so your next repo asks nothing and starts with
the same roles (`--roles` on a later init becomes the new default).
It takes seconds and never commits anything: `.agentrykit/` stays on your laptop (it goes into
`.git/info/exclude`, so `git status` stays clean). The gate is checked once in the background on HEAD
(`ak doctor` shows the result; the first merge runs it anyway). It also offers a sample ticket (read-only:
the chat says what the project does) so you can watch the team work.

**Sharing with your team:** `ak share` writes `AGENTRYKIT.md` at the repo root (project, commands, roles,
rules, plus a Conventions section you write yourself). Commit that one file. A teammate's `ak init` reads
it and asks them to approve its commands once (`ak trust`) before anything runs. Re-run `ak share` after
you change the setup; it shows what changed.

No questions at all: `ak init --yes`. Answers from a file: `ak init --from answers.toml` (examples in
`agentrykit/templates/answers/`). One value: `--set key=value`. Every setting, one by one: `ak init --ask-all`.
Change anything later with `ak config set` ([CONFIG](CONFIG.md)).

What it writes (all of it stays on this machine; only `AGENTRYKIT.md`, from `ak share`, is meant to be committed):

| Path | What |
|---|---|
| `.agentrykit/config.toml` | every setting ([CONFIG](CONFIG.md)) |
| `.agentrykit/rules.md` | ten short team rules; edit freely |
| `.agentrykit/roles/*.md` | one brief per role, ≤ 2 KB each |
| `.claude/settings.local.json` (not committed) | the guard hook: blocks push, tag, kill-by-pattern, … ([SAFETY](SAFETY.md)) |

The board, logs and locks live outside the repo, under `$XDG_STATE_HOME/agentrykit/`. Worktrees go
next to the repo, in `<repo>-wt/` (`worktree.dir` moves them).

## 3. Check (1 min)

```bash
ak doctor
```

It checks the tools, the guard, that your gate command runs, and the token budget of a worker's start
([TOKENS](TOKENS.md)), that Claude is signed in, and that you approved this repo's own commands
(`ak trust`). A `warn` line is advice, not a failure (for example `guard only` where the OS sandbox cannot run, such as in
a container: the guard still applies). Fix anything red before going on; `ak doctor --fix` fixes the ones it can, asking first.

## Strict setup (optional, recommended, about 5 minutes, needs `sudo`)

Without it, chats run as you inside Claude Code's OS sandbox where that works (`ak doctor`'s first line says
`contained` or `guard only`). Strict runs them as a second Unix user, so your keys, approvals and the main
checkout are out of their reach. What it does and does not cover: [SAFETY](SAFETY.md#the-three-tiers). Linux and
WSL2 only (keep the repo under your home folder, not `/mnt/c`); on macOS there is no strict mode.

```bash
claude                           # skip if already signed in (type /login): this one login serves every chat
ak strict setup --dry-run        # read what it will do: users, group, sudoers file, folders; changes nothing
ak strict on                     # runs the setup (one sudo session), then switches; asks first
ak doctor                        # first line: "safety: strict (agents run as ak-agent)"
```

- Finish or park what is running first: `ak strict on` refuses while a ticket is in progress, or add `--park`
  (each ticket is parked, its branch kept, and it resumes in a clone).
- The setup adds you to the group `ak-agents`. A new group counts after a new login: if `ak strict on` says
  so, log out and in once and run it again (the steps already done are not repeated).
- From now on `ak up` starts chats only while `ak doctor` passes, and merges still go through your gate on
  your side: read what a chat changed before you merge.
- Back: `ak strict off` (chats run as you again, the users stay); `ak strict remove` also deletes the users,
  the group and the sudoers file. `ak strict status` shows where you are.

## 4. Add a ticket (1 min)

```bash
ak board add --role developer --title "Add a /health endpoint" \
  --scope "GET /health returns 200 and the version" --details "acceptance: a test for it; gate green"
ak board list
```

Short form: `ak add "Add a /health endpoint"` (role developer). Small, clear ticket? Add `--model sonnet`. Write the done line so a stranger could check it.

**Coming from another board?** `ak import board board.json archive.json --inbox INBOX.md --dry-run` says what a
copy-in of a flat-JSON board would do (tickets, notes byte for byte, chat ids, `[P0]` in titles as priority, the
inbox with its `→ T-n` marks); drop `--dry-run` to do it. `ak import verify` prints the no-loss table (and writes
`import-report.json`); `ak export board --out DIR` writes the same JSON back, new tickets included (their AK priority as `[Pn] ` in the title). On the board
pane, `:` then "import" does the same without a shell.

## 5. Let it run (5 min)

```bash
ak dispatch          # starts one developer chat for the ticket, in a tmux window
ak up                # watch it, if you like (Ctrl-b d to leave it running)
```

The chat reads the ticket, makes its worktree (`ak wt new`), builds, runs your tests, then `ak merge`:
lock, rebase, your gate, fast-forward `main`. It notes the commit and test result on the ticket, sets it
to `review` and exits.

Several chats at once: each merge rebases onto whatever landed first, and if `main` moves during the
gate it rebases and gates again (`merge.rebase_retries`), unless the new commits touch none of its files. A real conflict goes back to the worker: the
conflicted files are listed in the output and on the ticket, and a ticket already in `review` is
requeued so a chat picks it up on the same branch.

Prefer pull requests? `ak config set merge.mode pr` (yours to set, like approvals): after the gate,
`ak merge` pushes the ticket branch to `merge.remote` and opens or updates a GitHub PR with `gh`;
`main` is not touched and merging the PR stays with you. It needs `gh auth login` and
`approvals.push = false`. Trains (`ak merge --train`) stay local-only.

## 6. Review (2 min)

```bash
ak board list --status review
ak board show T-1
git log --oneline -3
```

Happy: `ak board set T-1 --status done`. Not: `ak board requeue T-1 --note "what is missing"`.

## Talk to a worker

A worker that needs a decision sets its ticket `blocked` with the question and its default, and stops.
`ak status` lists it with the question under it:

```
blocked (needs you or the lead):
  T-4 Rename the users table
      ? Rename in place or copy? default: copy
```

The board pane and `ak status` also lead with one line, `1 needs you: T-4 asks "Rename in place or copy?…"`.
Answer it any of these ways:

- `ak answer T-4 "copy"`: the ticket goes back to work with your answer (`ak answer` alone lists what
  needs you; on the board pane, select the ticket and press `a`). Only you can: a chat that runs it is refused.
- `ak attach T-4` talks to it: a cockpit worker's window opens; a headless worker that is still running
  shows its output here (Ctrl-C stops following, not the worker); one that stopped to ask is reopened
  here (`claude --resume`, same flags and worktree), so you type the answer and it carries on.
- `ak board requeue T-4 --note "copy"`: a fresh worker starts with your answer on the ticket.

## No tmux (headless and WSL)

```bash
ak up --headless      # watcher + one dispatch, then `ak status` refreshing here; Ctrl-C leaves the team running
ak status --watch 5   # look again later, from any terminal
ak attach T-3         # follow one worker's output
ak down               # close the project until something new comes in, stop the watcher; also ends --headless for the next `ak up`
```

Headless workers are `claude -p` with the same lean flags, agent, guard and worktree as a cockpit
window, started in the background; each one's output goes to `logs/workers/T-n.jsonl` in the project's state directory (outside the repo; `ak status` prints the path).
You are the lead (no lead chat). For every start of this project: `ak config set launch.headless true`.
With no `tmux` on PATH the kit is headless on its own. `ak do "task"` never needs tmux.

On Windows, use WSL 2 (Ubuntu): install Python, git and Claude Code inside WSL, not on Windows, and keep the
repo in the Linux file system (`~/code/acme-app`, not `/mnt/c/...`: worktrees and file watching there are
slow and file modes break). `sudo apt install tmux` gives you the cockpit too; Windows Terminal shows it fine.
If a launch fails with "File name too long", set a short `TMUX_TMPDIR` (`ak doctor` says so).

## More than one project? Run `ak`

Set up each repo with `ak init` (it joins the machine's project list). Then run `ak` in your home folder (`~`):
Home opens one assistant over all of them, with a live table, one worker budget split by priority
(`ak projects priority acme-app high`) and a local page for the decisions that wait on you
(`ak home web`). See [MULTI-PROJECT](MULTI-PROJECT.md).

## Check finished work, and stop everything

- `ak review` lists the tickets waiting to be checked. `ak review T-7` shows what the worker said and the
  diff since main (coloured, paged), then asks: approve, reject, reply or skip. Without the questions:
  `ak review T-7 --approve`, `--reject "what to change"`, `--reply "a note"`. On the board pane: `r`.
- `ak stop` stops this project now: no new chats, its cockpit and running workers end, and the board pane,
  `ak status` and `ak projects list` say PAUSED. Tickets and worktrees stay. `ak stop --all` does it for every project
  on this machine. `ak resume` (or `ak resume --all`) lifts it; then `ak up`.

## Everything from the board pane, no shell

Every board action has a key on the cockpit's board pane: `n` add a ticket (role, priority, title, scope),
`c` note, `t` set status, `b` block (asks for the question), `p` park (asks when to un-park), `u` requeue,
`T` take it over yourself, `R` release it, `i` jot into the inbox, `I` route an inbox item to a ticket (an
existing T-n or a new one), plus `a` answer, `r` review and `s` settings. `?` lists them all; `:` or Ctrl-P
opens the command palette: type a few letters of any action or settings section and press Enter.
Screens and plugins add their own rows with `agentrykit.palette.register()`.

## Next

- The whole team at once (lead, watcher, dispatch): `ak up` (it checks the Claude login first); see it with `ak status`; stop with `ak down`.
- Back in the morning: `ak summary` says what needs you, what waits for review and what finished (`--since 24` for a day).
- Change anything (roles, models, caps, gate, Claude login, budget): press `s` on the cockpit's board pane, `ak settings`, or just ask the lead ([SETTINGS](SETTINGS.md)).
- Talk as a team: `ak config set channel.enabled true`, then press `m` on the cockpit's board pane for the channel (`/` search, `@` filter by name, `u` urgent only, `p` post, `i` import, `v` verify, `w` the web page's link), or `ak channel post "text @lead" [--urgent]` (or the text on stdin; it never waits more than 5 s), `ak channel read`, `ak channel search`. A post that @mentions a role (or @all) reaches the top chat through the watcher's digest, at once when urgent; with a separate lead, a post to @lead or @Manager reaches the lead's own chat instead (@all: both). Bring an old markdown channel along with `ak channel import CHANNEL.md` (copied byte for byte, one index entry per `## ` line; `ak channel verify` checks both).
- Cap the day's spend: `ak config set budget.daily_usd_max 25`: no new chats once today's estimate reaches $25 (running ones finish); `ak status` shows where you are ([TOKENS](TOKENS.md#daily--cap)).
- Workers start with a lean tool list. One that needs more asks (`ak tools ask`); you or the lead answer with `ak tools grant T-n` or `ak tools deny T-n --note "..."`. Tools you always allow: `ak config set launch.auto_grant_tools '["NotebookEdit"]'`.
- Let a lead chat triage and review for you: `ak launch lead`.
- More than one project ([MULTI-PROJECT](MULTI-PROJECT.md)): `ak init` registers each one on this machine (named after its folder);
  `ak projects list` shows them all with their board counts; `ak projects priority acme-app high`,
  `ak projects pause acme-app`, `ak projects remove acme-app` (forgets it, keeps its files).
  `ak projects rename acme-app acme-web` renames it everywhere AgentryKit shows it (config, tmux windows,
  live chats, open tickets; old notes stay, a note marks the rename); the folder and repo are untouched.
  Act on another project's board without opening it: `ak projects act acme-app board set T-4 --priority P0`
  (same verbs as `ak board`: add, set, requeue, claim; each one is noted on the ticket, logged in
  `logs/direct-actions.jsonl` and told to that project's top chat); `ak projects say acme-app "look at T-4"`
  types into its top chat, or queues the message until that chat starts.
- Every project at a glance: run `ak` in your home folder (or `ak home` anywhere; bare `ak` inside a set-up project opens its cockpit). The first run asks
  what to call your assistant; then a tmux session `agentrykit-home` opens with that main chat on the left
  and the project table and usage on the right. The main chat reads every board and talks to each
  project's Assistant for you. `ak home rename <name>`, `ak home down`.
  `ak home web` prints a local link (127.0.0.1, with a per-run key) to one page for all projects:
  the table above plus your decision queue (blocked tickets and reviews set with
  `ak board set T-4 --status review --ask-owner`), with their screenshots and diff; approve, reject
  or reply there (keys `j`/`k`, `a`, `x`, `r`, `o`). Approve records your decision; the project's
  top chat merges as usual.
- Roles later: `ak roles list` (enabled and available), `ak roles enable qa`, `ak roles disable qa`
  (warns about its open tickets; the lead stays), `ak roles new data-eng --from developer`. No restart needed.
- Tune any role to your taste (per project or for all of them): `ak roles edit developer --prefs`; see [ROLES](ROLES.md).
- See what it costs: `ak tokens --since 24h`.
- Doing a ticket yourself: `ak take T-3` (no agent is started on it, dispatch leaves it alone);
  `ak release T-3` gives it back to the queue.
- A team on one repo (experimental): share the board through GitHub Issues with
  `ak config set board.shared github` and `ak board sync` ([CONFIG](CONFIG.md#shared-board-for-a-team)).
- After `ak self-update`, if it says so: `ak config migrate` updates an older config file (keeps a `.bak`).
- A real session, start to end: [DEMO](DEMO.md).
