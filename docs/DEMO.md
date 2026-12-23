# Demo: one ticket, start to end

A real run on 2026-11-11 (both sample repos reset first with `ak uninstall --purge --yes`) against a small Node repo (`acme-notes`: a notes store and a tiny HTTP
server, `node --test`). One Claude account, Opus at medium effort, nothing else running, and nobody
touching the keyboard between `ak init` and the result. It was made with `tools/dogfood.sh`, which
runs the same commands you would type. The only edits are shortened paths and trimmed test output.

## 1. Set up

```console
$ ak init --yes --from agentrykit/templates/answers/solo-dev.toml \
    --set project.name=node-sample --set claude.config_dir=~/.claude
Running the gate once on HEAD (up to 10 min)...
AgentryKit for node-sample
  stack     node  (package.json)
  gate      npm run lint && npm test  (manifest: lint, test, medium confidence)
  setup     npm install
  branch    main   owner me
  machine   8 cores, 31.1 GB: 4 chats at once, 2 developers, 1 heavy slot(s)
  you       solo (--from): roles lead, developer, reviewer; report plain
  gate check checking in the background (`ak doctor` shows the result; the first merge runs it too)
Local only: .agentrykit/ is in .git/info/exclude, so git status stays clean
Share with your team: `ak share` writes AGENTRYKIT.md (commit that one file)
State (outside the repo): ~/.local/state/agentrykit/node-sample-4a39f6f2
Change anything: `ak config set <key> <value>` (this project), `ak profile set …` (you)
Next:
  ak add "<what to build>"     a first ticket
  ak up                       start the team

$ ak doctor -v
ok    claude             2.1.322 (Claude Code)
ok    guard              PreToolUse guard hook installed and blocking
ok    gate               npm run lint && npm test  (pass 1s)
ok    role developer     template ~355, brief ~471 tokens (max 1000/2000)
ok    budget developer   start ~16.0k (max 40k), after brief ~17.7k (max 55k)
...
ready: 0 failed, 0 warning(s)
```

Init read `package.json`, ran the gate once to prove it works, installed the guard hook and committed
its config. Doctor's start estimate uses the configured floor (15k); the real start was smaller (§4).

## 2. One ticket

```console
$ ak board add --role developer --title "Add POST /notes endpoint" \
    --scope "POST /notes with JSON {text} adds a note and returns 201 with it; empty text returns 400" \
    --details "acceptance: tests for both cases in test/; npm run lint && npm test green"
T-1

$ ak dispatch --role developer
started node-sample Developer · T-1 (opus/medium, ~/.claude) in %1
```

The chat opens in a tmux window. It reads its ticket packet, makes a worktree (`ak wt new T-1`),
writes the endpoint and two tests, runs them, and lands the change with `ak merge`. No folder-trust
question and no bypass warning: launch answers both ahead of time.

## 3. What came back (about a minute later)

```console
$ ak board show T-1
T-1  [review]  P1  Add POST /notes endpoint
role: developer  owner: node-sample Developer · T-1  model: role default

NOTES:
  09:27 node-sample Developer · T-1: claimed by node-sample Developer · T-1
  09:27 ak: ak merge: merged T-1 -> main @ 3aea0c6e5 (gate 0s)
  09:27 node-sample Developer · T-1: status in-progress -> review
  09:27 node-sample Developer · T-1: merged to main @ 3aea0c6e5. src/server.js POST /notes (201 + note;
        400 on empty/missing text or invalid JSON). test/server.test.js covers both cases.
        npm run lint && npm test: 4/4 pass.

$ git log --oneline 83ab0df..main
3aea0c6 POST /notes: 201 with note, 400 on empty text

$ npm run lint && npm test        # the gate again, on main
# tests 4
# pass 4
# fail 0
```

`main` moved by fast-forward only. The chat put the proof on the ticket and exited.

## 4. What it cost

```console
$ ak tokens --since 2h
group       sessions  input  output  cache_w  cache_r  $est
2026-11-11         2     18    2.7k    32.4k   106.5k  0.32
total $0.32 est over 2 sessions · first-call context median 13.8k, p90 13.9k · sub-agents 0% of $
```

The two-hour window also caught an earlier, stalled attempt at the same ticket (`ak tokens --by
ticket` separates them). The worker's first call was about 13k
tokens: Claude Code's own floor with the kit's lean tool list, plus the brief, the rules and the
ticket ([TOKENS](TOKENS.md)). An earlier run of the same ticket, before the lean tool list, started at
43.5k.

## The same run on a Python repo

`acme-calc` (unittest; init picked the gate `python3 -m unittest discover -s tests`), ticket "Add
multiply()". Under a minute after dispatch:

```console
  09:27 ak: ak merge: merged T-1 -> main @ 84ede451a (gate 0s)
  09:27 python-sample Developer · T-1: multiply(a,b) added; commit 84ede45 merged to main via gate;
        unittest discover: 3 tests OK (new test_multiply)

$ ak tokens --since 2h
total $0.24 est over 2 sessions · first-call context median 13.9k, p90 13.9k · sub-agents 0% of $
```

Both runs: `RESULT: PASS` (ticket in review, `main` moved, gate green on the new `main`).
The attempt before this one stalled: the guard hook's command had changed form and launch no longer
recognised it, so workers started without bypass and waited on a permission prompt. That is fixed;
finding it is what a run like this is for.
