# Roles: tune every role to your taste

Each role (lead, developer, reviewer, qa, ...) starts from a short brief shipped with the kit. You can
change any of it, for one project or for all of them, without losing kit upgrades.

## Layers

Lowest to highest. A higher layer wins.

| layer | file | applies to |
|---|---|---|
| shipped | inside the kit | everyone |
| user | `~/.config/agentrykit/roles/<role>.md` | every project on this machine |
| project | `.agentrykit/roles/<role>.md` | this project (on this laptop; `ak share` puts the role list in `AGENTRYKIT.md`) |
| ticket | a ticket note starting `prefs:` | that ticket only |

An override file can be either kind, or both:

- **Preferences only** (most people): a file that holds just a `## My preferences` block. Its lines are
  added under the brief. Every layer's block is kept, in layer order, so a project can add to yours.
- **Full replacement**: text before `## My preferences` replaces the brief. The highest one wins.

`_all.md` in a layer is preferences for every role (`ak roles edit all`).

```
## My preferences
- Reports: plain words, three lines at most.
- Plan in hours, not days.
- Ask only with a default you would take.
```

Placeholders such as `{{project}}`, `{{owner}}` and `{{gate}}` keep working in overrides; they are filled
from `.agentrykit/config.toml` when a chat starts.

## Safety block

Every brief ends with the kit's safety rules: obey `.agentrykit/rules.md`, never push, tag, release or
deploy without the configured command and the owner's word, merge only with `ak merge`, never kill by
pattern. It is added after every layer, so no override or ticket note can remove it. The guard hook
enforces the same rules on the commands themselves ([SAFETY](SAFETY.md)).

## The main chat

`main` is not a project role: it is the one machine-wide Personal Assistant that `ak home` opens
(brief `roles/main.md`, cwd `_home/` in the kit's state dir, tools Bash and Read, guard rule set `home`).
It never works a ticket; it reads every project and acts through `ak projects act|say`.

## Commands

```
ak roles show developer --layers         # which file each part came from, plus the role's settings
ak roles show developer --ticket T-12    # the brief a chat for T-12 would get
ak roles edit developer --prefs          # add a few preference lines (project layer)
ak roles edit reviewer --add "Be strict about tests"   # one preference line, no editor (what the top chat runs)
ak roles edit developer --user           # full copy of the current text into your layer, in $EDITOR
ak roles edit all --user                 # preferences for every role, every project
ak roles diff developer                  # your text against the shipped brief
ak roles reset developer [--user]        # drop that layer's override
ak roles set developer effort high       # model, effort, cap, tools, skills, mcp, autocompact, merges, kind
ak roles new data-eng --from developer --cap 2   # a custom role; enabled, dispatch picks it up
ak roles list                            # enabled first, then available packs, one line each
ak roles enable qa [--cap 2]             # a shipped or custom role on, with its defaults
ak roles disable qa                      # off (brief files kept); warns and lists its open tickets; not the top chat
```

`edit` writes the project layer inside a project and the user layer elsewhere; `--user` / `--project`
choose. A file you open and close unchanged is not kept.

All of this is also on the cockpit's settings screen (press `s`) and in plain words to the top chat
(the assistant, or the lead; [USER-TYPES](USER-TYPES.md#the-top-chat))
([SETTINGS](SETTINGS.md)).

For one ticket: `ak board set T-12 --note "prefs: screenshots in the report"`.

## Upgrades

A newer kit never overwrites your files. A full override remembers which shipped brief it started from;
when that brief changes, `ak doctor` warns: *shipped developer brief changed since your project override,
see ak roles diff developer*. Take what you want from the diff, then `ak roles diff developer --ack`.
Preference-only files need nothing: they sit on top of the new brief.

## Bring your preferences

`ak profile import --from prefs.toml` copies profile keys and writes `[role_preferences]` into your user
layer (lines already there are skipped; a full override's text is never touched):

```toml
[models]
default = "opus"
effort = "medium"

[role_preferences]
all = ["Plain, short reports", "Plan in hours"]
lead = ["Ask the owner only with a default you would take"]
```

Size: a rendered brief should stay near 2 KB; `ak doctor` flags big ones.

## Importing an existing team

Already running agents with your own definitions and briefs? Bring them in verbatim; the sources are only read.

- `ak roles import <folder|file>...` — Claude Code agent files (a `name:` frontmatter) and role briefs (named
  `<role>.md`) become project overrides in `.agentrykit/roles/<role>.md`: the agent's body, then its brief,
  byte for byte (a `## Learned` section too). `model`, `effort` and `tools` from the frontmatter go to
  `[roles.<role>]`. A shared name prefix (`acme-developer`) is dropped; `manager` becomes `lead`
  (`--map old=new` for more); any other name becomes a custom role. A hand-made override is kept unless
  `--force`. The sha256 of every imported part is in `.agentrykit/roles/imported.json`.
- `ak rules import <md>...` — rules files copied verbatim to `.agentrykit/rules/`; `rules.md` gets a short
  section naming them. `ak rules list|show` reads them; the cockpit shows them on **L** (also in the `:` palette).
- `ak import caps <file>` — `key=value  # comment` lines: a role name sets `roles.<role>.cap`; `heavy_slots`,
  `mem_floor_gb` (or `mem_min_gb`), `<kind>_max_hold_min` (or `heavy_limit_<kind>`), `<kind>_slots` (or
  `heavy_<kind>_max`) and any other `limits.*` name set `[limits]`. Keys the kit has no setting for are listed
  as engine-owned in the report, a value the kit refuses is listed as REJECTED (exit 1); nothing is dropped
  silently. `--map key=limits.x` or `--map key=engine` decides a key yourself.
- `ak import chats <file>` — `role session-id` lines (another setup's solo chats, e.g. its lead and
  assistant): each id becomes the role's own chat, so its next start resumes THAT chat (`--resume`), and the
  transcript gets a name in the Claude config dir the chats run on (one file, hard-linked). `manager` maps to `lead`
  unless `--role-map` says otherwise. A transcript that is not found is REJECTED (exit 1); an id the kit
  already holds for a different chat is kept unless `--force`.
- `ak import verify-text` re-checks every imported role part and rules file against the manifest and the source.

Each takes `--dry-run` and `--json`, is safe to re-run ("unchanged"), and writes
`.agentrykit/import/<kind>-report.json`. In the cockpit, **M** (or `:` then "import") opens the same imports: pick one, give paths,
read the dry run, then apply. An imported brief is never a doctor failure; set
`budget.imported_brief_tokens_max` to get a warning above a size.
