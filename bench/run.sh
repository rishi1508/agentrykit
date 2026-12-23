#!/usr/bin/env bash
# One benchmark run: the same ticket, plain headless Claude Code (p) or an AgentryKit worker (a).
#
#   bench/run.sh p|a <task-id> <runs-dir>      runs-dir holds base/ (the sample repo, committed on main)
#
# Env: BENCH_MODEL (sonnet), BENCH_EFFORT (high: what dispatch gives a sonnet ticket), BENCH_TIMEOUT_MIN (25).
# Writes <runs-dir>/<p|a>-<task>.result.json: wall-clock, exit, score (score.py), and the run's paths.
set -uo pipefail
MODE=$1; TASK=$2; R=$(cd "$3" && pwd)
HERE=$(cd "$(dirname "$0")" && pwd); KIT=$(dirname "$HERE")
MODEL=${BENCH_MODEL:-sonnet}; EFFORT=${BENCH_EFFORT:-high}; TMO=${BENCH_TIMEOUT_MIN:-25}
field() { python3 -c "import json,sys;t=[t for t in json.load(open('$HERE/tasks.json')) if t['id']=='$TASK'][0];print(t['$1'])"; }
TITLE=$(field title); SCOPE=$(field scope); DETAILS=$(field details)
REPO=$R/$MODE-$TASK; OUT=$R/$MODE-$TASK.result.json
rm -rf "$REPO" "$R/s-$TASK"; cp -r "$R/base" "$REPO"; cd "$REPO" || exit 2
# a clean child: no inherited Claude session variables (we may be started from inside a chat)
for v in $(env | grep -oE '^(CLAUDECODE|CLAUDE_CODE_[A-Z_]+|AI_AGENT|CLAUDE_PID|CLAUDE_JOB_DIR|CLAUDE_EFFORT)='); do unset "${v%=}"; done
BASE=$(git rev-parse HEAD)

if [ "$MODE" = p ]; then
  PROMPT=$(printf '%s\n\n%s\n\n%s\n\nCommit your change when done.\n' "$TITLE" "$SCOPE" "$DETAILS")
  t0=$(date +%s.%N)
  timeout "${TMO}m" claude -p "$PROMPT" --model "$MODEL" --effort "$EFFORT" --output-format json \
    --dangerously-skip-permissions > "$R/p-$TASK.claude.json" 2> "$R/p-$TASK.stderr"
  rc=$?; t1=$(date +%s.%N)
  status=$([ $rc = 0 ] && echo done || echo "exit-$rc")
  # score what the session left, committed or not (a harness commit, not a human touch)
  if [ -n "$(git status --porcelain)" ]; then git add -A && git -c user.name=bench -c user.email=b@example.invalid commit -qm "bench: uncommitted leftovers"; leftovers=1; else leftovers=0; fi
  REF=HEAD
else
  BIN=$R/.ak-bin; AK_BIN=$BIN sh "$KIT/install.sh" >/dev/null; export PATH="$BIN:$PATH"
  export XDG_STATE_HOME=$R/s-$TASK
  unset TMUX; export TMUX_TMPDIR=$R/.tmux-$TASK; mkdir -p "$TMUX_TMPDIR"
  ak init --yes --from "$KIT/agentrykit/templates/answers/solo-dev.toml" --set "project.name=bench-$TASK" > "$R/a-$TASK.init.log" 2>&1 || { echo "init failed"; exit 1; }
  git add -A; git -c user.name=bench -c user.email=b@example.invalid commit -qm "agentrykit: init" || true
  BASE=$(git rev-parse HEAD)
  TID=$(ak board add --role developer --title "$TITLE" --scope "$SCOPE" --details "$DETAILS" --model "$MODEL" 2>&1 | grep -oE 'T-[0-9]+' | head -1)
  t0=$(date +%s.%N)
  ak dispatch --role developer > "$R/a-$TASK.dispatch.log" 2>&1 || { echo "dispatch failed"; cat "$R/a-$TASK.dispatch.log"; exit 1; }
  deadline=$(( $(date +%s) + TMO * 60 )); status=""
  while [ "$(date +%s)" -lt "$deadline" ]; do
    status=$(ak board list --all --json 2>/dev/null | python3 -c "import json,sys
for t in json.load(sys.stdin):
    if t['id']=='$TID': print(t['status'])")
    case "$status" in review|done|blocked|parked) break;; esac
    # the chat never started or died: stop waiting (recorded as a loss)
    if grep -q "launch failed" <(ak board show "$TID" 2>/dev/null); then status="launch-failed"; break; fi
    if [ $(( $(date +%s) - ${t0%.*} )) -gt 90 ] && [ -z "$(tmux list-panes -a -F '#{@ak_ticket}' 2>/dev/null | grep T-)" ]; then status="no-chat:$status"; break; fi
    sleep 10
  done
  t1=$(date +%s.%N)
  # let the chat retire, then stop this run's own tmux server
  for _ in 1 2 3 4 5 6; do [ -z "$(tmux list-panes -a -F '#{@ak_ticket}' 2>/dev/null | grep T-)" ] && break; sleep 10; done
  ak board show "$TID" > "$R/a-$TASK.ticket.txt" 2>&1
  env -u TMUX tmux -S "$TMUX_TMPDIR/tmux-$(id -u)/default" kill-server 2>/dev/null || true
  [ -n "$(git status --porcelain)" ] && leftovers=1 || leftovers=0
  REF=main
fi
SCORE=$(python3 "$HERE/score.py" "$TASK" "$REPO" "$BASE" "$REF")
git diff "$BASE" "$REF" -- . ':!.agentrykit' ':!.claude' > "$R/$MODE-$TASK.diff"
python3 - "$OUT" <<PY
import json, sys
json.dump({"mode": "$MODE", "task": "$TASK", "status": "$status", "wall_s": round($t1 - $t0, 1),
           "leftovers": $leftovers, "repo": "$REPO", "state": "$R/s-$TASK", "score": json.loads('''$SCORE''')},
          open(sys.argv[1], "w"), indent=1)
PY
cat "$OUT"
