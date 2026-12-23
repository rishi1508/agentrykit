# Before a release

The test suite runs on every merge. Before a release, also:

1. **The install.** `tools/install-test.sh` installs the kit in a clean container (docker or podman) and runs the
   README's commands. It uses a stand-in `claude`, so it needs no login.
2. **A real chat.** `AK_REAL_PANE=1 python3 -m pytest -q tests/test_real_pane.py` types into a real Claude Code pane. It
   needs a signed-in `claude` and spends a few tokens.
3. **The strict tier**, when `strict_setup.py`, `akd.py` or the guard changed. On a Linux machine or VM you can reset:
   `ak strict setup --dry-run`, `ak strict on`, then `ak doctor` shows no failure. From a chat, reading `sign.key`
   under `_owner/`, writing another ticket's board file and writing `settings.json` in the shared Claude config dir
   each fail with a permission error. `ak strict remove` takes it all back.
4. **The numbers.** Raise the version in `agentrykit/__init__.py` and `pyproject.toml`, and write the changes in
   `CHANGELOG.md`.
