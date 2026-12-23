# Working on AgentryKit

## A change, start to finish

1. Clone the repo, run `install.sh`, then `ak init` in the clone: the kit is built with itself.
2. File the work: `ak add "..."`, with what is in and out. To see each other's tickets, turn on the shared board
   (`ak board sync`, [CONFIG](docs/CONFIG.md#shared-board-for-a-team)).
3. Build it in the ticket's own worktree (`ak wt new T-n`, or let a worker do it). A fix starts with a failing test.
4. `ak merge --ticket T-n` runs the full tests on top of your local `main` and lands it only when they pass. Never commit on `main`
   by hand.
5. Push a branch and open a pull request: what changed, why, and how you tested it. The other person reads it before
   it goes in.

Pull requests are welcome! This repository is an export of a private one, so a request merged here directly would be
overwritten by the next export: we apply an accepted change there first, and it comes back here with your name on it.

## House rules

- Python 3.11+, standard library only.
- Tests are unittest classes, run with `python3 -m pytest` (not `unittest discover`: `tests/conftest.py` isolates the
  state folder and fails a test that leaves a process running).
- After changing `agentrykit/config.py`, run `python3 tools/gen_docs.py`; a test checks the generated pages.
- Read a process through `agentrykit/procfs.py`, never `/proc` directly: macOS has none.
- Shared helpers go in `agentrykit/util.py`. Each command module exposes `register(subparsers)`.
- Nothing personal in the repo: no names, emails, project names or machine paths. Use `acme-app`. What only you need
  goes in your own config (`ak setup`, `ak settings`, `~/.config/agentrykit/`).
- `tools/install-test.sh` installs the kit in a clean container and runs the README (needs docker or podman).
- Real chat test, opt-in: `AK_REAL_PANE=1 python3 -m pytest -q tests/test_real_pane.py`. It needs a signed-in `claude`
  and spends a few tokens.
