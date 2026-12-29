# Tokens: what a team costs and how the kit keeps it low

Most of the cost of an agent team is context: every call re-reads everything the chat has seen. The
kit's defaults come from measuring a busy real team (180+ worker chats over two days).

## What we measured

| What | Context |
|---|---|
| Claude Code's own floor (system prompt + all built-in tool schemas), no project | ~33k tokens |
| The same floor with the kit's lean tool list (`launch.tools`) | ~12k |
| The skills list, with slash commands on (the default) | ~4k |
| MCP connectors and browser tools, in an interactive start | ~8-12k (estimate) |
| A typical project's CLAUDE.md + personal memory + agent file | ~7k |
| Worker first call, before these rules | 56k (median) |
| Lead chats, median / p90 | 220-285k / 420k |
| Sub-agents | about a third of all spend |

## The rules the kit applies

1. **Lean start.** A worker's first call should be ≤ `budget.start_tokens_max` (40k) and ≤
   `budget.after_brief_tokens_max` (55k) once it has read its ticket and brief. `ak doctor` estimates
   both and fails above them; `ak doctor --probe` measures a real start.
2. **Lean tools.** Worker chats start with `--tools=` the role's list (`roles.<name>.tools`, else
   `launch.tools`); the full built-in set adds ~20k to every call. `all` restores it. The top chat and the
   lead get the full set unless their own role sets `tools`.
   A worker that needs a tool outside its list does not fail the ticket: it commits, runs
   `ak tools ask T-n NotebookEdit --why "..." --checkpoint "..."` and retires. Tools in
   `launch.auto_grant_tools` (`["*"]` = any) are granted at once; anything else blocks the ticket for the
   lead (`ak tools grant T-n` / `ak tools deny T-n --note "..."`; shown in `ak status`). The next start of
   that ticket gets the role's list plus its granted tools, from the checkpoint. Under `ak do` you answer y/N.
3. **Only the MCP a role uses.** Chats get the servers in `mcp.default` and `roles.<name>.mcp`, plus the
   account's claude.ai connectors (deferred behind ToolSearch); `roles.<name>.connectors = false` drops the
   connectors (`--strict-mcp-config`) for a role that never needs them.
4. **Slash commands on.** Every chat keeps slash commands and the skills list
   (~4k tokens; `ak doctor` shows it but does not hold it to the start budget). To save it:
   `ak config set launch.slash_commands false` (every role) or `ak config set roles.<name>.slash_commands
   false` (one role); a role that lists `skills` keeps them either way.
5. **Small text, hard caps.** Role brief ≤ 2 KB (tested), `rules.md` ≤ `budget.rules_tokens_max`, read by
   number. Workers start with project settings only (`launch.setting_sources = "project"`), so no
   personal memory.
6. **The ticket is the packet.** The dispatcher hands the chat its ticket; the chat reads only what the
   ticket needs.
7. **No idle cost.** Workers never watch anything. The lead is woken at most once per
   `lead.digest_minutes`, and only when something needs it (blocked, review, merge, gate failure).
8. **Bounded growth.** `roles.<name>.autocompact` (150k workers, 300k lead). Claude Code compacts
   about 32k below the setting: 150k = at about 118k, 230k = at about 198k. A ticket too big for that is
   handed over with a checkpoint, not compacted again and again.
9. **Sub-agent cap.** `limits.subagents_per_ticket` (3), stated in every brief.
10. **Right model per ticket.** Default `models.default` / `models.effort` (Opus, medium). The lead may
   set `models.clear_ticket_model` (Sonnet, high) on small, clear, already-planned tickets.
11. **Concurrency follows the gate.** More developer chats than your gate can merge only queue up.
    Start with `roles.developer.cap = 2` and raise it while merges keep flowing.

## See it

```bash
ak tokens --since 24h              # first-call, median and p90 context; cache read/write; output; est. $
ak tokens --by role
ak tokens --by ticket              # includes sub-agents
```

With `report.daily_cost_line = true` the lead gets one line a day: **$ per merge** and **$ per ticket
shipped**. If a change to your setup does not move that number, it did not help.

## Pace

`budget.pace_target_pct` (80) is the share of each usage window the team aims to use, leaving room for
you. Dispatch holds new chats when the login is near it or shows the limit screen.

## Daily $ cap

`budget.daily_usd_max` (0, the default, = off) is a hard stop in dollars: once today's estimated spend (the same
transcripts x price table as `ak tokens`, since local midnight, cached 5 min) reaches it, dispatch and
`ak do` start no new chat until midnight. Running chats finish their ticket. Every screen shows the cost:
`ak status` and the board pane show `cost today $x of $y cap: ok | past the 80% pace target | STOPPED`
(or `cost today $x · no daily cap (set budget.daily_usd_max)`), `ak status` adds `cost by ticket today`,
`ak show T-n` adds the ticket's `cost today`, and Home shows each project's cost and cap. The watcher
tells the lead at the pace target and (urgently) at the cap. An unreadable spend never stops work. The older
`budget.daily_usd` (alerts only) still counts as the cap when the new key is unset.
