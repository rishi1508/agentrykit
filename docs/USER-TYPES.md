# Who AgentryKit is for

The first `ak init` on a machine asks one question: which roles, as one pre-ticked list (assistant, developer,
reviewer). Ticking **lead** as well (a separate team lead under the assistant) makes you an `owner`; otherwise
you are `solo`. Both are saved in your
profile, so later repos ask nothing. A repo that already has `.agentrykit/` makes you a `member` without
asking. The type (`project.user_type`) picks the defaults below; change any of them later with
`ak config set …`, or pick a type outright with `ak init --user-type lead` (or `ak profile set
project.user_type lead`).

| You are | `user_type` | Roles by default | Who talks to you | What you do day to day |
|---|---|---|---|---|
| A developer using agents on your own repo | `solo` | assistant, developer, reviewer | **{project}'s Assistant**, which also runs the team (or nobody: `lead.mode = "none"`) | say what you want; read `review` tickets |
| A team lead setting it up for others | `lead` | lead, developer, reviewer + any you pick (qa, ops, …) | the lead chat | write the config and rules, then `ak share` and commit `AGENTRYKIT.md` |
| A non-technical owner | `owner` | assistant, lead, developer, reviewer | **only the assistant** | say what you want in plain words; answer the batched questions; approve money, messages and releases |
| Joining a repo that has `AGENTRYKIT.md` (or an older committed `.agentrykit/`) | `member` | whatever the team shared | the team's lead | `ak init` only sets up your machine: state dir, guard hook, cockpit |

## How each one starts

```bash
ak init                                   # asks 0-2 questions (gate if unsure; roles on a new machine)
ak init --yes                             # asks nothing: detected defaults + your profile
ak init --user-type owner                 # pick the type without the question
ak init --from answers.toml               # no questions: answers from a file
```

Example answer files ship in `agentrykit/templates/answers/`: `solo-dev.toml`, `team-lead.toml`,
`owner.toml`, `member.toml`.

## What changes by type

- **solo**: `limits.max_chats` 16 (a ceiling; usage pacing and memory decide how many run), every approval on. Your one chat is
  "{project}'s Assistant": it takes your requests, answers blocked tickets, reviews and gets the watcher's
  digest. With `lead.mode = "none"` you review yourself with `ak board list --status review`.
- **lead**: as solo, plus release/deploy commands so `ops` has something to run. Commit
  `.agentrykit/config.toml`, `rules.md` and `roles/` so the whole team shares them.
- **owner**: the assistant role is added and is the only voice you hear. Reports follow `report.style`
  (`short` for this type) and stay quiet in `schedule.quiet_hours`. Every approval stays on: nothing is
  pushed, released, paid for or sent without your word.
- **member**: the team's config is kept as it is. Your machine gets its own state dir (board, locks,
  worktrees), so two clones never share a board.

## Roles

`ak roles list` shows them. Core: **lead** (runs the team under the assistant in team setups),
**developer**, **reviewer**. **assistant** is the chat you talk to (the "top chat"); it runs the team when
there is no lead. Optional: **ops**,
**qa**, **analyst**, **support**, **growth**, **compliance**, **explainer**, **evangelist**.

Turn one on or off later with `ak roles enable qa` / `ak roles disable qa`. Add your own with
`ak roles new data-eng` (it starts from the developer brief; `--from qa` picks another, and it is enabled
at once), then tune it with `ak roles edit data-eng`.
`ak roles show <name>` prints a brief as a chat will see it, with your config filled in.

## The top chat

Exactly one chat talks to you: the **top chat**. It is the assistant when that role is on, else the lead.
The cockpit opens it in a window named after the role, the watcher wakes it, it may change the team's
settings, and `ak roles disable` refuses it.

Upgrading a solo setup made before this: a config with `[roles.lead]` and no `[roles.assistant]` is read
as the assistant, and the first `ak cockpit up`, `ak doctor`, watcher pass or `ak roles enable` writes the
move: `[roles.lead]` becomes `[roles.assistant]` (model, effort, cap and the rest kept),
`.agentrykit/roles/lead.md` becomes `assistant.md` (its preferences are appended if one already exists;
the old file is kept as `lead.md.migrated`), and open lead tickets move to the assistant. `ak doctor`
says so once. Team setups (`owner`, `lead`, `member`) are left as they are. To get a separate lead back:
`ak roles enable lead`.

In a team setup with both, the assistant is "{project}'s Assistant" and the lead chat is "{project} Lead"
(its role key stays `lead`); the assistant passes work to the lead.

## More than one project

Whatever your type in each repo, one machine-wide **main chat** can sit above all of them: run `ak`
outside any project. It talks to each "{project}'s Assistant", starts them when there is work and closes
them when idle, and splits one worker budget across projects by priority. A `member` sees the team's
projects like any other; the registry and Home are per machine and never committed.
See [MULTI-PROJECT](MULTI-PROJECT.md).
