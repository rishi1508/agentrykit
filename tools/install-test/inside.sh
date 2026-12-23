#!/bin/bash
# Runs inside the install-test container only, as the ordinary user `dev`: QUICKSTART word for word, a step at a
# time, with a verdict and the seconds for each. Argument: clone | pipx (how the kit gets installed).
set -u
METHOD=${1:-clone}
LOG=$HOME/steps.log
: > "$LOG"
SUMMARY=()
FAILS=0

step() {   # step "name" command...: runs it, shows its last lines, records PASS/FAIL and the seconds
  local name=$1; shift
  local t0=$SECONDS out
  out=$(bash -e -o pipefail -c "$*" 2>&1); local rc=$?
  local secs=$((SECONDS - t0))
  { echo "---- $name (rc=$rc, ${secs}s)"; echo "$out"; } >> "$LOG"
  echo "---- $name"; echo "$out" | tail -${STEP_TAIL:-12}
  if [ $rc = 0 ]; then SUMMARY+=("PASS  ${secs}s  $name"); else SUMMARY+=("FAIL  ${secs}s  $name (rc=$rc)"); FAILS=$((FAILS+1)); fi
  return $rc
}

# §0 What you need
step "0. tools: git >= 2.38, Python >= 3.11, tmux >= 3.2" '
  git --version && python3 --version && tmux -V
  python3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)"
  [ "$(printf "2.38\n%s\n" "$(git --version | cut -d" " -f3)" | sort -V | head -1)" = 2.38 ]'

# §1 Install the kit
if [ "$METHOD" = clone ]; then
  step "1. git clone <repo> ~/agentrykit" 'git clone -q /src ~/agentrykit && echo cloned'
  step "1. ~/agentrykit/install.sh" '~/agentrykit/install.sh'
else
  step "1. clone and build the wheel (pipx run build --wheel)" '
    git clone -q /src ~/build-src && cd ~/build-src && pipx run build --wheel 2>&1 | tail -3 && ls dist'
  step "1. pipx install dist/agentrykit-*.whl" 'cd ~/build-src && pipx install dist/agentrykit-*.whl'
fi
export PATH="$HOME/.local/bin:$PATH"       # what the installer tells a new machine to do
step "1. ak --version" 'ak --version'

step "1. ak setup --yes: ready with one login, every add-on off" '
  ak setup --yes | tee ~/setup.out
  grep -q "^Ready" ~/setup.out && [ "$(grep -c "^off " ~/setup.out)" = 3 ] && ! grep -q "^on " ~/setup.out'

# a sample repo: a few lines of Python and a test, in git
step "sample repo ~/code/acme-app" '
  mkdir -p ~/code/acme-app/tests && cd ~/code/acme-app && git init -q -b main
  git config user.name "Test Person"; git config user.email test@example.invalid
  printf "[project]\nname = \"acme-app\"\nversion = \"1.0\"\nrequires-python = \">=3.11\"\n" > pyproject.toml
  printf "VERSION = \"1.0\"\n\ndef add(a, b):\n    return a + b\n" > app.py
  printf "import unittest\nimport app\n\nclass T(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(app.add(1, 2), 3)\n" > tests/test_app.py
  git add -A && git commit -q -m "first" && git log --oneline'

# §2 Set up your repo (--yes: the no-questions form; the prompt cannot be typed into here)
step "2. cd ~/code/acme-app && ak init --yes" 'cd ~/code/acme-app && ak init --yes'
step "2. what init wrote (table in §2)" '
  cd ~/code/acme-app
  test -f .agentrykit/config.toml && test -f .agentrykit/rules.md && ls .agentrykit/roles/*.md >/dev/null
  test -f .claude/settings.local.json
  ! git status --short | grep -q settings.local
  ak profile show | head -5'

# §3 Check
STEP_TAIL=40 step "3. ak doctor: 0 failed; the only warning is the OS sandbox (a container has no bwrap)" '
  cd ~/code/acme-app && ak doctor | tee ~/doctor.out
  grep -q "ready: 0 failed" ~/doctor.out
  [ "$(grep -c "^warn" ~/doctor.out)" = "$(grep -c "^warn  sandbox" ~/doctor.out)" ]'

# One task, no setup. A terminal is needed for the question, so `script` gives it one and `y` answers it.
step "ak do \"Add a /health ...\" (a terminal; y at the merge question)" '
  cd ~/code/acme-app
  printf "y\n" | script -qec "ak do \"Add a /health endpoint that returns 200 and the version\"" /dev/null
  git log --oneline -2 && test -f done-T-1.txt && git status --short | wc -l | grep -qx 0'
step "ak do --yes \"...\" (in a script)" '
  cd ~/code/acme-app
  ak do --yes "Add a /version endpoint" && git log --oneline -2'
step "no tests (§0, 'No tests?'): ak init proposes a smoke gate for a Python repo" '
  mkdir -p ~/code/notests && cd ~/code/notests && git init -q -b main && git config user.name "Test Person" && git config user.email test@example.invalid
  printf "[project]\nname = \"notests\"\nversion = \"1\"\n" > pyproject.toml; echo "x = 1" > m.py
  git add -A && git commit -q -m first
  ak init --yes >/dev/null
  grep -q "compileall" .agentrykit/config.toml
  ak do --yes "Add a y variable" | tail -3'
step "ak do refuses a repo with no gate (the safety net, §2 note)" '
  mkdir -p ~/code/bare && cd ~/code/bare && git init -q -b main && git config user.name "Test Person" && git config user.email test@example.invalid
  echo "# bare" > README.md && git add -A && git commit -q -m first
  ak init --yes >/dev/null
  out=$(ak do --yes "anything" 2>&1) || true
  echo "$out"; echo "$out" | grep -q "no gate configured"'

# §4 Add a ticket, §6 review
step "4. ak board add / ak board list" '
  cd ~/code/acme-app
  ak board add --role developer --title "Add a /health endpoint" --scope "GET /health returns 200" --details "acceptance: a test for it; gate green"
  ak board list'
step "4. ak add \"...\" (short form)" 'cd ~/code/acme-app && ak add "Add a /version endpoint" && ak board list'
step "6. ak board list --status review / ak summary" 'cd ~/code/acme-app && ak board list --status review; ak summary'

# README, Daily use: Home, in a real tmux server, from the home folder
step "ak home: the Home chat runs with its brief, the ticker and the page" '
  cd ~ && ak home up --no-attach && sleep 5
  tmux list-panes -s -t agentrykit-home -F "#{window_name} #{pane_dead} #{pane_current_command}"
  tmux capture-pane -p -t agentrykit-home:main.0 | grep "stub Home chat"
  grep -q "Personal Assistant over every AgentryKit project" ~/.local/state/agentrykit/_home/.claude/agents/agentrykit-main.md
  ! grep -rqi ardia ~/.local/state/agentrykit/_home/.claude/agents/agentrykit-main.md
  ak home say "hello" && ak projects list | grep -q acme-app'
step "ak home down" 'ak home down && ! tmux has-session -t agentrykit-home 2>/dev/null'

echo; echo "=============== $METHOD: summary"
printf '%s\n' "${SUMMARY[@]}"
echo "full output of every step: $LOG (inside the container)"
[ $FAILS = 0 ]
