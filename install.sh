#!/bin/sh
# Link `ak` and `agentrykit` into ~/.local/bin (or $AK_BIN). Edits no shell rc file and no Claude settings
# (`ak launch` later marks the project trusted in .claude.json; see docs/SAFETY.md).
set -eu
KIT=$(cd "$(dirname "$0")" && pwd)
BIN=${AK_BIN:-$HOME/.local/bin}
PY=${PYTHON:-python3}
"$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' || { echo "need Python >= 3.11 ($PY)"; exit 1; }
mkdir -p "$BIN"
for name in ak agentrykit; do
  target="$BIN/$name"
  if [ -e "$target" ] && ! grep -q "agentrykit-launcher" "$target" 2>/dev/null; then
    echo "skip $target: exists and is not ours"; continue
  fi
  printf '#!/bin/sh\n# agentrykit-launcher\nPYTHONPATH="%s${PYTHONPATH:+:$PYTHONPATH}" exec %s -P -m agentrykit "$@"\n' "$KIT" "$PY" > "$target"
  chmod +x "$target"
  echo "linked $target"
done
case ":$PATH:" in *":$BIN:"*) ;; *) echo "add $BIN to your PATH";; esac
echo "next: ak setup (once), then: cd <your repo> && ak init"
