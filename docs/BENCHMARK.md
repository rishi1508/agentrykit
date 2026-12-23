# Benchmark: AgentryKit vs plain Claude Code

The same 6 tickets, done twice on the same sample repo: once by plain headless Claude Code, once by an
AgentryKit worker. Run on 2026-11-11, Claude Code 2.1.322, one Claude login, one run at a time.

**Short version.** Both sides finished all 6 tickets with the gate green and a hidden acceptance check
passing, with no human touches. AgentryKit cost **39% less** ($0.77 vs $1.26), mostly because its
workers start lean (14k tokens of context vs 27k). Wall-clock was about the same. Plain Claude Code
**won the blind quality read** (3 wins, 3 ties, 0 losses). Its diffs carried a few more docstrings and
tests, and once it fixed a real bug next to the task. The AgentryKit worker reported that bug on the
ticket instead.

**Where each fits.** AgentryKit is best for a backlog of well-scoped tasks run in parallel and
unattended, with a merge gate and a guard. For one exploratory task, plain Claude Code is simpler and
can be cheaper.

## Setup

| | Plain Claude Code | AgentryKit |
|---|---|---|
| How | `claude -p "<ticket>" --dangerously-skip-permissions --output-format json`, one fresh session per task, default tools, the account's normal user settings | `ak init --yes` (solo answers), `ak board add … --model sonnet`, `ak dispatch`: one worker in tmux, in its own worktree, landing through `ak merge` |
| Model | Sonnet, effort high | Sonnet, effort high (what dispatch gives a ticket marked `--model sonnet`) |
| Prompt | title + scope + acceptance + "Commit your change when done." | the same title, scope and acceptance as the ticket |
| Safety | no guard; bypass permissions (a headless run has to skip prompts somehow) | guard hook installed; bypass only behind it |
| Done when | the process exits | the ticket reaches `review` (merged to `main` through the gate) |

We chose Sonnet on both sides to keep the cost down. AgentryKit's default is Opus at medium effort;
this run used the kit's own rule for small, clear tickets.

**Sample repo.** `bench/sample/`: `tally`, a small expense ledger in Python stdlib (~300 lines, 11
unittest tests, gate `make test`). Each task starts from the same commit, in a fresh copy.

**Tickets** (`bench/tasks.json`):

| id | kind | what |
|---|---|---|
| fix-1 | small fix | the monthly report drops the last day of the month (`between` is exclusive) |
| fix-2 | small fix | accept `1,234.50`, Indian `12,00,000`, a leading `+`; still reject junk |
| feat-1 | feature | `tally export MONTH` as CSV, `--out FILE` |
| feat-2 | feature | monthly budgets per category, `OVER food by 50.00` in the report |
| refactor | refactor | one `store.py` for the duplicated JSON read/atomic-write code, files byte-identical |
| tests | test-writing | tests for the untested `recurring.py` |

**Scoring.** `bench/score.py` runs on what each side left behind (AgentryKit's `main`; plain's HEAD,
after committing any leftovers):

- **Gate:** the repo's own tests.
- **Hidden check:** acceptance tests the agents never saw (`bench/checks/`). For the test-writing task,
  it is mutation testing instead: 10 hand-written mutants of `recurring.py`, and the task passes when
  the new tests kill at least 8.
- **Tokens and $:** from the transcripts, with the kit's own counter (`agentrykit.tokens`, sub-agents
  included), via `bench/tally_tokens.py`.
- **Quality:** a separate Sonnet sub-agent saw each pair of diffs, labelled X/Y in shuffled order, and
  scored them 1-10 without knowing which side made which.

## Results

| task | side | gate | hidden | wall s | calls | first ctx | total tokens | $ | diff | quality |
|---|---|---|---|---|---|---|---|---|---|---|
| fix-1 | plain | pass | 1/1 | 14.4 | 6 | 26.9k | 204.6k | 0.164 | 2 files +7 −1 | 9 |
| fix-1 | kit | pass | 1/1 | 32.6 | 10 | 13.8k | 171.7k | 0.142 | 2 files +7 −1 | 9 |
| fix-2 | plain | pass | 2/2 | 26.5 | 7 | 27.0k | 242.5k | 0.200 | 2 files +29 −2 | 8 |
| fix-2 | kit | pass | 2/2 | 21.2 | 6 | 13.9k | 103.5k | 0.105 | 2 files +22 −3 | 8 |
| feat-1 | plain | pass | 2/2 | 29.7 | 6 | 27.0k | 225.9k | 0.229 | 5 files +69 −5 | **8** |
| feat-1 | kit | pass | 2/2 | 31.4 | 9 | 13.9k | 173.6k | 0.144 | 3 files +50 −1 | 7 |
| feat-2 | plain | pass | 2/2 | 36.2 | 6 | 27.1k | 226.3k | 0.248 | 6 files +77 −2 | 7 |
| feat-2 | kit | pass | 2/2 | 31.8 | 6 | 14.0k | 113.8k | 0.129 | 5 files +74 −3 | 7 |
| refactor | plain | pass | 3/3 | 26.8 | 6 | 27.0k | 214.4k | 0.213 | 4 files +81 −26 | **8** |
| refactor | kit | pass | 3/3 | 21.0 | 6 | 13.9k | 108.2k | 0.117 | 4 files +77 −26 | 7 |
| tests | plain | pass | 10/10 mutants | 30.2 | 4 | 27.0k | 143.3k | 0.206 | 1 file +152 | **8** |
| tests | kit | pass | 10/10 mutants | 31.4 | 5 | 13.8k | 93.0k | 0.137 | 1 file +180 | 7 |

| total | gate | hidden | wall | tokens | $ | quality (sum) | human touches |
|---|---|---|---|---|---|---|---|
| plain | 6/6 | 6/6 | 164 s | 1,257k | **1.26** | **48** | 0 |
| kit | 6/6 | 6/6 | 169 s | **764k** | **0.77** | 45 | 0 |

"Total tokens" is input + output + cache writes + cache reads. Cache reads make up about 85% of it, and
they are what the price table charges least for. The $ figures are list-price estimates
(`agentrykit/tokens.py` prices). Raw data is in `bench/results/2026-11-11/`: `runs.jsonl`,
`tokens.jsonl`, `blind-review.json`, `blind-key.json`, every diff, and the workers' ticket notes.

## Wins

- **Cost: 39% less per ticket on average, and lower on every ticket.** Almost all of the saving is
  the start. A worker's first call carried 13.9k tokens, against 27.0k for plain Claude Code with its
  full tool set and the account's user settings. Every later call re-reads that start, so the gap grows
  with each turn. The gap was largest on fix-2 and feat-2 (−48% each).
- **Every change went through the gate.** Each worker merged with `ak merge`: lock, rebase, gate,
  fast-forward. It noted the commit and test result on its ticket, then exited. Plain Claude Code
  committed straight onto its branch, and no gate re-ran the tests afterwards.
- **Scope discipline, with the finding kept.** On feat-1 the worker found the `between` bug (fix-1), noted
  it on its ticket as `FINDING (not fixed, out of scope)` and left it alone. With several tickets running
  in parallel, this keeps diffs from colliding. It cost a point in the quality read, though (see Losses).
- **Behind a guard.** The workers ran unattended with bypass permissions only because the guard hook
  blocks push, tag and destructive commands. The plain runs had bypass permissions and no guard.

## Losses

- **The blind quality read went to plain Claude Code: 3 wins, 3 ties, 0 losses for AgentryKit.**
  - *feat-1:* plain fixed the `between` bug too, so its export includes the 30th. The reviewer scored
    that higher even though it was out of scope.
  - *refactor:* plain's `store.py` had docstrings and a test that a failed write leaves the old file.
  - *tests:* plain's tests had more edge cases, although both killed 10/10 mutants and the kit's file
    was longer.

  Our reading: the lean brief ("touch only what the ticket needs") and the smaller context trade a little
  polish for cost. The plain runs also had the account's user-level instructions, which this run did not
  isolate. The differences were small (one point out of ten each), and every diff passed the hidden
  checks.
- **Small tickets are slower.** fix-1 took 32.6 s with the kit and 14.4 s plain. Most of the gap is
  fixed overhead: tmux start, reading the ticket packet, the worktree, `ak merge`, the board notes, and up
  to 10 s of polling in the harness. Across all six tickets the totals came out level (169 s vs 164 s).
- **More set-up.** The kit needs `ak init` (no questions with `--yes`, gate checked once) and tmux, and
  someone has to write each ticket. Plain Claude Code needs nothing.
- **A launch failure that only a person would notice.** The first kit attempt at fix-1 failed: the tmux
  socket path under a long `TMUX_TMPDIR` was over the OS limit ("File name too long"). Dispatch put the
  ticket back on the board, but nothing told anyone, and the ticket sat until a person looked. We reran it
  from a short path, and that rerun is the one in the table. Detecting this, and saying so in
  `ak doctor` and `ak status`, is a gap.

## What this does not show

- The kit's main case is **several tickets in parallel**, unattended, for hours. Here they ran one at a
  time, on purpose, to compare like with like. The value of parallel runs, the merge lock and the
  guard on a busy repo is not measured here.
- Six small tickets on a 300-line repo. A larger repo makes each call's context bigger on both sides.
- One run per cell, so the per-ticket numbers are noisy. The direction of the cost result held on all
  six tickets. The quality differences are each one point.
- The lead role was not used: a person wrote the tickets. A lead chat costs extra (see
  [TOKENS](TOKENS.md)).
- The whole benchmark used about 2.3M tokens (~$2.3), including one failed plain run, the failed kit
  launch and the blind reviewer. That was above the 1.5M we planned; most of it was cache reads.

## Reproduce

```bash
R=~/.cache/akb; mkdir -p $R && cp -r bench/sample $R/base
(cd $R/base && git init -q -b main && git add -A && git commit -qm base)
bench/run.sh p fix-1 $R          # plain;  bench/run.sh a fix-1 $R  for the kit
python3 bench/tally_tokens.py $R  # tokens and $ per run
```

Keep the runs directory short. The tmux socket lives under it, and a long path breaks the launch (see
Losses).
