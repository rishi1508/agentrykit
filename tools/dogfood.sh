#!/usr/bin/env bash
# Dogfood AgentryKit on a scratch repo: init, one ticket, a real worker chat, `ak merge`, check main moved.
#
#   tools/dogfood.sh <repo> <answers.toml> "<title>" "<scope>" "<details>" [timeout_min]
#
# Env: DOGFOOD_ACCOUNT  a Claude config dir to pin the chat to (written to claude.config_dir in the SCRATCH
#                       repo's config only; never into the kit). Unset = the current login.
#      DOGFOOD_LOG      transcript file (default <repo>/../dogfood-<name>.log)
# Exit: 0 = ticket reached review/done and main moved with the gate green; 1 = it did not; 2 = usage.
set -uo pipefail
[ $# -ge 5 ] || { sed -n 2,10p "$0"; exit 2; }
REPO=$(cd "$1" && pwd); ANSWERS=$(cd "$(dirname "$2")" && pwd)/$(basename "$2")
TITLE=$3; SCOPE=$4; DETAILS=$5; TIMEOUT_MIN=${6:-40}
KIT=$(cd "$(dirname "$0")/.." && pwd)
NAME=$(basename "$REPO")
LOG=${DOGFOOD_LOG:-$(dirname "$REPO")/dogfood-$NAME.log}
BIN=$(dirname "$REPO")/.dogfood-bin
export PYTHONPATH="$KIT${PYTHONPATH:+:$PYTHONPATH}"
AK_BIN=$BIN sh "$KIT/install.sh" >/dev/null
export PATH="$BIN:$PATH"
# A tmux server of our own: windows inherit this env (PATH with `ak`), and no other tmux session is touched.
unset TMUX; export TMUX_TMPDIR=$(dirname "$REPO")/.dogfood-tmux; mkdir -p "$TMUX_TMPDIR"

: > "$LOG"
step() { printf '\n$ %s\n' "$*" | tee -a "$LOG"; "$@" 2>&1 | tee -a "$LOG"; return "${PIPESTATUS[0]}"; }
say() { printf '%s\n' "$*" | tee -a "$LOG"; }

cd "$REPO" || exit 2
say "# dogfood $NAME, $(date -u +%Y-%m-%dT%H:%MZ), kit $(git -C "$KIT" rev-parse --short HEAD)"
BEFORE=$(git rev-parse main)

SETS=(--set "project.name=$NAME")
[ -n "${DOGFOOD_ACCOUNT:-}" ] && SETS+=(--set "claude.config_dir=$DOGFOOD_ACCOUNT")
step ak init --yes --from "$ANSWERS" "${SETS[@]}" || exit 1
if ak guard status 2>&1 | grep -q "NOT installed"; then
  say "init did not install the guard; an unattended chat would stall"; exit 1
fi
step git add -A
step git -c user.name=agentrykit -c user.email=dogfood@example.invalid commit -qm "agentrykit: init" || true
BEFORE=$(git rev-parse main)
step ak doctor || say "(doctor reported problems; continuing so the run shows them)"

TID=$(ak board add --role developer --title "$TITLE" --scope "$SCOPE" --details "$DETAILS" 2>>"$LOG" | grep -oE 'T-[0-9]+' | head -1)
[ -n "$TID" ] || { say "could not add the ticket"; exit 1; }
say "$ ak board add --role developer --title \"$TITLE\" ...   -> $TID"
step ak dispatch --role developer || { say "dispatch failed"; exit 1; }

say "(waiting up to ${TIMEOUT_MIN} min for $TID to reach review or done)"
deadline=$(( $(date +%s) + TIMEOUT_MIN * 60 ))
status=""
while [ "$(date +%s)" -lt "$deadline" ]; do
  status=$(ak board list --all --json 2>/dev/null | python3 -c "
import json,sys
for t in json.load(sys.stdin):
    if t['id']=='$TID': print(t['status'])")
  case "$status" in review|done|blocked|parked) break;; esac
  sleep 20
done
say "$TID status: ${status:-unknown}"
step ak board show "$TID"
AFTER=$(git rev-parse main)
step git log --oneline "$BEFORE..main"
ok=1
if [ "$AFTER" != "$BEFORE" ] && { [ "$status" = review ] || [ "$status" = done ]; }; then
  say "(main moved ${BEFORE:0:7} -> ${AFTER:0:7}; re-running the gate on main)"
  gate=$(ak config get commands.gate)
  step bash -c "$gate" && ok=0
fi
step ak tokens --since 2h || true
tmux kill-session -t "=agentrykit-$NAME" 2>/dev/null || true   # this run's session, on our own server
say "RESULT: $([ $ok = 0 ] && echo PASS || echo FAIL)"
exit $ok
