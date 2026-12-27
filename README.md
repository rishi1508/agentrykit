<p align="center">
  <img src="docs/assets/agentrykit.svg" width="180" alt="AgentryKit logo: three coloured strands woven into a knot around one white line">
</p>

# AgentryKit

AgentryKit runs a small team of Claude Code chats on your git repo, on your own machine.

You write tickets, or tell an assistant chat what you want and it writes them. For each ticket the kit starts one
fresh chat in its own git worktree. The chat builds and tests the change, and it reaches `main` only through one
locked merge gate that runs your tests (`ak merge`). You see the board, the diffs and the questions that need you.

- **Good for:** a backlog of clear, separate tasks that can run side by side while you do something else.
- **Not for:** one exploratory task. Plain Claude Code is simpler there and can be cheaper ([BENCHMARK](docs/BENCHMARK.md)).
- **What it is:** plain files and Python's standard library. No server, no database, no account with us. Your setup
  (`.agentrykit/`) stays out of git; tickets and logs live outside the repo.

## Read this first: what it lets AI agents do

The kit runs AI agents on your computer that nobody watches. By default:

- Its chats start with Claude Code's permission prompts **off** (`--dangerously-skip-permissions`), so they can work
  unattended. They run commands and edit files **as you**: what your user can read or change, a chat may be able to.
- A guard hook stands in for the prompts. It refuses push, tag, deploy, reading secrets, deleting outside the
  worktree and the like. It reads commands and can be fooled: a script that a chat writes and then runs is not
  inspected. **It is a seatbelt, not a sandbox.** Chats may also approve this repo's gate command (`ak trust`) and
  accept commits made on `main` by hand; the kit records each one and shows it to you, but only strict mode refuses it.
- Where your system allows it, shell commands also run inside Claude Code's own OS sandbox. `ak doctor` says on its
  first line which protection you have. The strongest one, *strict*, runs the chats as a separate Unix user (Linux
  and WSL 2 only, needs `sudo` once).
- **47 mode** (`ak --47`, or `launch.mode47`) takes the guard and the sandbox away too. It is off until you turn it
  on. Use it only where you would let a stranger type into your terminal.

Do not point it at untrusted code, a hostile repo or tickets from strangers; use a separate machine or VM for those.
Keep production credentials off the machine. If you want the prompts back, set
`ak config set launch.permission_mode default`. The whole picture, with what each protection does not cover:
[SAFETY](docs/SAFETY.md).

## Install

You need Linux, macOS or WSL 2, `git` 2.38+, Python 3.11+, `tmux` 3.2+ and
[Claude Code](https://code.claude.com/docs/en/setup), signed in. The kit runs on that one Claude login.

```sh
git clone https://github.com/rishi1508/agentrykit ~/agentrykit
~/agentrykit/install.sh                  # links `ak` into ~/.local/bin; edits nothing else
export PATH="$HOME/.local/bin:$PATH"     # only if the installer asks for it; add it to your shell profile too
ak setup                                 # checks the tools, asks your name and your assistant's, lists the add-ons
```

A wheel works too: `pipx run build --wheel`, then `pipx install dist/agentrykit-*.whl` (`--force` to update). It is not
on PyPI.

## First project

```sh
cd ~/code/your-repo                      # any git repo; with no tests, init proposes a minimal gate
ak init                                  # finds your test and build commands, writes .agentrykit/ (never committed)
ak doctor                                # says what is missing, with the fix
ak do "Add a /health endpoint"           # one small ticket: a chat builds it, you see the diff, the gate merges it
```

The longer walk-through is [QUICKSTART](docs/QUICKSTART.md) (15 minutes).

## Daily use

- `ak home` opens Home: one chat, with the name you gave it, over all your projects. Tell it what you want; it
  writes the tickets, follows them and asks you only what is yours to decide. [MULTI-PROJECT](docs/MULTI-PROJECT.md).
- `ak` inside a project opens that project's cockpit: its assistant, the board and the workers.
- `ak add "..."` files a ticket, `ak board list` shows them, `ak answer` replies to one that waits for you.
- `ak home down` closes Home, `ak down` closes a project; tickets and chats are kept. A closed
  project stays closed until something new comes in: a message, a new ticket.
- Your own standing rules for Home go in `~/.config/agentrykit/roles/main.md`, for every project's chats in
  `~/.config/agentrykit/roles/_all.md`. They stay on your machine.

Change any setting from a menu (`ak settings`) or by asking the assistant: [SETTINGS](docs/SETTINGS.md),
[CONFIG](docs/CONFIG.md). Costs: [TOKENS](docs/TOKENS.md). The Ardia browser, Slack alerts and the phone watcher are
optional and off: [ADDONS](docs/ADDONS.md). Your own commands and checks: [PLUGINS](docs/PLUGINS.md).

`ak self-update --check` says whether a new version waits; `ak self-update` brings a clone up to date (fast-forward
only, only when you run it). Your settings, boards and chats live outside the clone and are not touched.

## Tests on a computer you also work on

Several chats that test at once can make a computer slow. The queue is on; the rest is off until you set it:

- `ak slot run -- <command>` puts a heavy test or build in a queue; the guard sends a chat that starts one directly there.
- `[home] one_heavy_run = 1` lets one heavy run go at a time on the whole machine; `one_run_in_use_min = 15` holds it
  to one while you are at the keyboard, when `one_heavy_run` allows two (GNOME only).
- `[home] full_test_hours = "2-8"` keeps whole test suites for the night; by day a merge runs the changed piece's tests.
- `ak load` and the pane under the board show what CPU and memory go to: tests, chats, the kit itself, other programs.
- `ak cloud run` can send a test job to one of Claude's cloud machines. It is off; read what leaves your computer first.

Details: [SAFETY](docs/SAFETY.md), [CONFIG](docs/CONFIG.md#cloud).

## Usage bars

Home and the Status page show how much of your 5-hour and weekly Claude limits is left. The kit takes the numbers from
Claude Code itself: it opens a throwaway `claude` session in tmux, types `/usage` and reads the screen, and it keeps
what Claude Code passes to its status line. It never opens your login token. What that means in practice:

- It needs tmux and an interactive, signed-in `claude`; without tmux there are no bars.
- The numbers are some minutes old (`usage.read_every_min`, 12), and each says its age.
- Claude's usage page is sometimes busy. The last good numbers then stay up, marked with their age.
- If a Claude Code update changes that screen, the bars can go blank until the kit is updated.

## Platform support

| Platform | Status |
|---|---|
| Linux | Supported. Developed and tested here. |
| macOS | Partial, with little real use so far. **Strict mode is missing**: chats always run as you. Also missing: start at login, the memory guard, the temp folder clean-up. |
| Windows | Not supported natively (the kit needs `fcntl`, `termios` and tmux). WSL 2 is Linux and works as Linux. |

On each of them the kit installs from a clone or as a wheel with `pipx` (see Install).

## What it does not do (yet)

- **Issue trackers:** GitHub Issues only (`ak board sync`). No Linear or Jira; write those tickets with `ak add`.
- **Models:** Claude Code only. Other models and agent CLIs are not supported.
- **Schedules:** no recurring tickets; use cron to run `ak add`. One ticket can wait: `ak board set T-n --status parked`
  with `--until-time`, `--until-ticket` or `--until-file` puts it back in the queue by itself when that has come.

## Contributing, security, licence

Changes go through a pull request: [CONTRIBUTING](CONTRIBUTING.md). Two people can share one board through GitHub
Issues ([CONFIG](docs/CONFIG.md#shared-board-for-a-team)). Report a security problem privately: [SECURITY](SECURITY.md).
What changed: [CHANGELOG](CHANGELOG.md). Licence: [MIT](LICENSE). AgentryKit is an independent project, not made or
endorsed by Anthropic.
