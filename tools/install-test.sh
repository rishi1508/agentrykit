#!/bin/sh
# Clean-machine install test: follows docs/QUICKSTART.md in a throwaway container with no AgentryKit
# state: install the kit (a clone + install.sh, and a pipx wheel, each in its own fresh container), set up a sample
# repo with `ak init`, run `ak do` against a stub `claude` (no account, no network for the model), then `ak doctor`.
# Prints each step with pass/fail and seconds. Needs docker or podman (AK_BOUNDARY_ENGINE or AK_ENGINE picks one).
#   tools/install-test.sh [clone|pipx|all]   default all     --print shows the commands and runs nothing.
set -eu
cd "$(dirname "$0")/.."
METHOD=all
PRINT=
for a in "$@"; do
  case "$a" in
    --print) PRINT=1 ;;
    clone|pipx|all) METHOD=$a ;;
    *) echo "usage: tools/install-test.sh [clone|pipx|all] [--print]" >&2; exit 2 ;;
  esac
done
ENGINE=${AK_ENGINE:-${AK_BOUNDARY_ENGINE:-}}
if [ -z "$ENGINE" ]; then
  for e in docker podman /snap/bin/docker; do
    if command -v "$e" >/dev/null 2>&1; then ENGINE=$e; break; fi
  done
fi
IMAGE=agentrykit-install-test:local
CTX=$(mktemp -d)
trap 'rm -rf "$CTX"' EXIT
BUILD="tar -C $CTX -c . | $ENGINE build -t $IMAGE -"   # context on stdin: a snap docker cannot read /tmp or dot-dirs
if [ -n "$PRINT" ]; then
  echo "git clone HEAD into $CTX/src, copy tools/install-test/{Dockerfile,stub-claude} next to it"
  echo "$BUILD"
  echo "$ENGINE run --rm --init $IMAGE $METHOD"
  exit 0
fi
if [ -z "$ENGINE" ]; then
  echo "install-test: needs docker or podman" >&2
  exit 2
fi
# the build context is a clone of the committed HEAD: what a stranger gets from `git clone`
git clone -q --no-hardlinks "$PWD" "$CTX/src"
cp tools/install-test/Dockerfile tools/install-test/stub-claude "$CTX/"
sh -c "$BUILD" >"$CTX/build.log" 2>&1 || { tail -30 "$CTX/build.log"; echo "install-test: image build failed" >&2; exit 1; }
rc=0
if [ "$METHOD" = all ]; then methods="clone pipx"; else methods=$METHOD; fi
for m in $methods; do
  echo "=============== install method: $m (fresh container)"
  $ENGINE run --rm --init "$IMAGE" "$m" || rc=1
done
[ $rc = 0 ] && echo "install-test: ALL PASSED" || echo "install-test: FAILED" >&2
exit $rc
