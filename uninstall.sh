#!/bin/sh
# Remove the launchers install.sh wrote. Per-project cleanup is `ak uninstall` in each repo.
set -eu
BIN=${AK_BIN:-$HOME/.local/bin}
for name in ak agentrykit; do
  if grep -q "agentrykit-launcher" "$BIN/$name" 2>/dev/null; then rm "$BIN/$name"; echo "removed $BIN/$name"; fi
done
