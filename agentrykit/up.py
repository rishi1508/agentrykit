"""`ak up`: start the team in one step = cockpit (lead + board), the watcher, one dispatch, then attach.
`ak up --headless` (or launch.headless, or no tmux on PATH): no cockpit; the watcher, one dispatch, then the
status refreshing in this terminal. Workers run as `claude -p` (see headless.py); the human is the lead.
`ak down` is the reverse: close the cockpit, stop the watcher, clear the --headless switch.
`ak status`: one look at the team = cockpit up/down, running workers, board counts, blocked tickets
and the watcher (pid, last tick).

Composition only: cockpit/dispatch (B) and the watcher (C) stay where they live.
"""
from __future__ import annotations

import importlib
import sys


def _run(argv: list[str]) -> int:
    from .cli import main
    return main(argv) or 0


def _has(module: str) -> bool:
    try:
        importlib.import_module(module)
        return True
    except ModuleNotFoundError:
        return False


def start_watcher(root, cfg) -> str:
    """Start the one background watcher (`watcher.start`: detached, flocked pid file). Returns what it did."""
    from . import watcher
    return watcher.start(root)


def start_akd() -> None:
    """The strict tier's broker where no systemd/launchd unit runs it; else nothing."""
    from . import akd
    if akd.wanted():
        try:
            print(akd.start())
        except Exception as e:   # noqa: BLE001 - doctor reports a broker that does not answer
            print(f"warning: akd not started: {e}", file=sys.stderr)


def up(no_attach: bool = False, run=_run, watcher=start_watcher, headless: bool = False, follow=None) -> int:
    from . import board as B
    from . import headless as H
    from . import strict_migrate
    start_akd()
    if strict_migrate.up_gate():
        return 1
    if headless or H.enabled(B.kit_config(B.project_root()), B.kit_state_dir()):
        return up_headless(no_attach, run, watcher, follow or watch_status, asked=headless)
    rc = run(["cockpit", "up", "--no-attach"])
    if rc:
        return rc
    if _has("agentrykit.watcher"):
        from . import board as B
        root = B.project_root()
        try:
            print(watcher(root, B.kit_config(root)))
        except Exception as e:   # noqa: BLE001 - the team still works without the watcher; doctor reports it
            print(f"warning: watcher not started: {e}", file=sys.stderr)
    run(["dispatch"])   # nothing queued is fine; a failed dispatch must not stop the cockpit
    if no_attach:
        return 0
    return run(["cockpit", "up"])   # already up: this only attaches


def up_headless(no_attach, run, watcher, follow, asked: bool = True) -> int:
    import shutil
    from . import board as B
    from . import headless as H
    root = B.project_root()
    state = B.kit_state_dir(root)
    opened(state)
    if asked:
        H.marker(state).parent.mkdir(parents=True, exist_ok=True)
        H.marker(state).write_text(B.now() + "\n")
    print("headless: no tmux; workers run as `claude -p` in the background" +
          ("" if shutil.which("tmux") else " (tmux is not installed)"))
    try:
        print(watcher(root, B.kit_config(root)))
    except Exception as e:   # noqa: BLE001
        print(f"warning: watcher not started: {e}", file=sys.stderr)
    run(["dispatch"])
    print("follow a worker: ak attach T-n · stop the team: ak down")
    if no_attach:
        return 0
    return follow()


def _reap() -> None:
    """Workers started by this process (its dispatch) are its children: collect the ones that ended."""
    import os
    try:
        while os.waitpid(-1, os.WNOHANG)[0]:
            pass
    except ChildProcessError:
        pass


def watch_status(every: float = 5.0, rounds: int | None = None, out=None) -> int:
    """`ak status` refreshing in this terminal until Ctrl-C; the team keeps running."""
    import time
    out = out or sys.stdout
    n = 0
    try:
        while rounds is None or n < rounds:
            _reap()
            text = status()
            if out.isatty():
                out.write("\x1b[H\x1b[2J")
            out.write(text + f"\n\n(refreshing every {every:g} s; Ctrl-C leaves the team running)\n")
            out.flush()
            n += 1
            if rounds is None or n < rounds:
                time.sleep(every)
    except KeyboardInterrupt:
        print("\nThe team keeps running. `ak status` to look again, `ak down` to stop it.")
    return 0


def stop_watcher(root) -> str:
    from . import watcher
    return watcher.stop(root)


def _closed_file(state):
    return state / "closed-at"


def closed_at(state):
    """When `ak down` closed this project; None = it was not, or it was started since."""
    from . import board as B
    try:
        return B.parse_time(_closed_file(state).read_text().strip())
    except (OSError, ValueError):
        return None


def opened(state) -> None:
    """The project starts: what `ak down` said no longer counts."""
    _closed_file(state).unlink(missing_ok=True)


def down(run=_run, stopper=stop_watcher) -> int:
    """Close the cockpit, then stop the watcher by its recorded pid. The machine ticker then leaves the project
    closed until somebody sends it something new to do (home_tick.should_start)."""
    rc = run(["cockpit", "down"])
    from . import board as B
    from . import headless as H
    try:
        H.marker(B.kit_state_dir()).unlink(missing_ok=True)
    except Exception:   # noqa: BLE001 - no state dir: nothing to clear
        pass
    try:
        msg = stopper(B.project_root())
    except Exception as e:   # noqa: BLE001 - say what broke, keep the cockpit result
        print(f"warning: watcher not stopped: {e}", file=sys.stderr)
        return rc or 1
    print(msg)
    if not rc:      # last: what closing itself changed on the board is older than this
        from .util import atomic_write
        state = B.kit_state_dir()
        state.mkdir(parents=True, exist_ok=True)
        atomic_write(_closed_file(state), B.now() + "\n")
    return rc or (1 if "did not stop" in msg else 0)


def status() -> str:
    from . import board as B
    from . import cockpit
    root = B.project_root()
    text = cockpit.status(root, B.kit_config(root))
    if _has("agentrykit.watcher"):
        from . import watcher
        import re
        from . import term
        text += "\n" + re.sub(r"\d{4}-\d\d-\d\dT[\d:.]+(?:Z|[+-]\d\d:?\d\d)?", lambda m: term.local_hm(m.group()),
                              watcher.status_text(root).splitlines()[0])
    return text


def _cmd_status(a) -> int:
    if a.watch:
        return watch_status(a.watch)
    print(status())
    return 0


def preflight(root, cfg, login=None) -> int:
    """Before a team starts: the repo's own commands approved (asks once, never blocks) and a Claude login that
    works (a signed-out login is one plain line here, not a row of chats that die at start)."""
    import os
    from pathlib import Path
    from . import account as A
    from . import login as LG
    from . import trust
    login = login or LG.status
    trust.ensure(root, cfg)
    dirs = A.configured(getattr(cfg, "data", cfg))
    dirs = [d for d in dirs if Path(os.path.expanduser(d)).is_dir()] or ([] if dirs else [""])
    states = {d: login(d) for d in dirs}
    out = [d for d, (st, _) in states.items() if st == "out"]
    for d in out:
        print(f"{d or 'Claude'}: not signed in. Sign in: {LG.how(d)}", file=sys.stderr)
    if out and len(out) == len(states):
        print("Nothing started: the Claude login is not signed in.", file=sys.stderr)
        return 1
    return 0


def _cmd(a) -> int:
    import argparse
    import os
    from . import board as B
    from . import home as H
    from . import stop
    if not os.environ.get("AGENTRYKIT_ROOT") and H.launch_rule()[0] == "home":
        # `ak up` in ~ opens Home, as bare `ak` does: ~ is never a project of its own
        return H._cmd(argparse.Namespace(action="up", no_attach=a.no_attach))
    root = B.project_root()
    if stop.is_paused(root):   # `ak stop` holds until `ak resume`, as dispatch does
        print("This project is stopped (`ak stop`): nothing started. `ak resume`, then `ak up`.", file=sys.stderr)
        return 1
    rc = preflight(root, B.kit_config(root))
    if rc:
        return rc
    return up(no_attach=a.no_attach, headless=a.headless)


def summary(hours: float = 12.0) -> str:
    """What changed on the board while you were away: what needs you first, then review, then finished."""
    import datetime as dt
    from . import board as B
    cut = dt.datetime.now().astimezone() - dt.timedelta(hours=hours)
    rows = [t for t in B.board_for().all(include_archive=True) if B.parse_time(t["updated"]) > cut]
    span = f"the last {hours:g} h"
    if not rows:
        return f"Nothing changed on the board in {span}."

    def last_word(t: dict) -> str:
        said = [n["text"] for n in t.get("notes") or [] if not n["text"].startswith(("status ", "added ("))]
        return f": {said[-1][:120]}" if said else ""
    from . import dispatch as D
    from . import launch as L
    from .util import boot_id
    live, boot = L.live_panes(B.kit_config()), boot_id()
    for t in rows:      # after a reboot the board still says in-progress; only a live chat is "running"
        if D.chat_gone(t, live, boot):
            t["status"] = "no-chat"
    out = [f"Since {cut:%a %H:%M} ({span}):"]
    for status, head, extra in (("blocked", "Needs you", True), ("review", "Waiting for your review", False),
                                ("done", "Finished", False), ("in-progress", "Still running", False),
                                ("no-chat", "In progress, but no chat runs it (`ak up` requeues it)", False),
                                ("queued", "Queued", False)):
        group = [t for t in rows if t["status"] == ("triaged" if status == "queued" else status)
                 or (status == "queued" and t["status"] == "new")]
        if group:
            out.append(f"{head} ({len(group)}):")
            out += [f"  {t['id']}  {t['title']}{last_word(t) if extra else ''}" for t in group]
    if any(t["status"] == "blocked" for t in rows):
        first = next(t["id"] for t in rows if t["status"] == "blocked")
        out.append(f"Answer one: ak answer {first} \"<your answer>\"")
    return "\n".join(out)


def _cmd_summary(a) -> int:
    print(summary(a.since))
    return 0


def _cmd_down(a) -> int:
    return down()


def register(sub) -> None:
    p = sub.add_parser("up", help="start the team: cockpit (lead + board), watcher, dispatch; then attach")
    p.add_argument("--no-attach", action="store_true", help="start everything but stay in this shell")
    p.add_argument("--headless", action="store_true",
                   help="no tmux: workers run in the background (claude -p), status shows here; until ak down")
    p.set_defaults(func=_cmd)
    d = sub.add_parser("down", help="stop the team: close the cockpit and stop the watcher")
    d.set_defaults(func=_cmd_down)
    m = sub.add_parser("summary", help="what ran while you were away: needs you, waiting for review, finished")
    m.add_argument("--since", type=float, default=12.0, metavar="HOURS", help="look back this many hours (default 12)")
    m.set_defaults(func=_cmd_summary)
    s = sub.add_parser("status", help="the team at a glance: cockpit, workers, board counts, watcher")
    s.add_argument("--watch", type=float, metavar="SEC", help="refresh every SEC seconds until Ctrl-C")
    s.set_defaults(func=_cmd_status)
