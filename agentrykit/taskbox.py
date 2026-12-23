"""The cockpit's task box (`ak board taskbox`, the small pane under the board): type a task, press Enter.

With a top chat (the Assistant, or the Lead) the task goes into the inbox and the top chat is told at once, so
it turns it into a ticket and gets it started. Without one (`lead.mode = "none"`) the
box files the ticket itself, for the default role. The screen is cleared before every prompt, so an old prompt
line never stays on it, and a failure keeps what you typed (↑ brings it back).

Above the prompt, like Claude Code's footer: the permission mode (normal, or 47: no blockers), where it comes from
(this project, the machine default, or an `ak --47` run) and what Shift+Tab does next. Shift+Tab cycles
normal → 47 for this project → 47 for every project → normal; it runs in the owner's own pane, so it may turn
47 mode on (owner.refusal still decides). The box repaints when the mode changes elsewhere.
"""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path

from agentrykit import term

PROMPT = "New task › "
HINT = "Type, then Enter. Long lines wrap."
ADDED = "Added. {who} is on it."
FILED = "Added {tid}. It starts when a chat is free."
REDRAW = "\x1b[47~"   # a key nobody types, sent to the pane on a resize so readline redraws the typed line
FAILED = "Could not add that ({err}). Press ↑ then Enter to try again."
MARK = "@@ak-mode@@"  # Shift+Tab types this at the end of the line and presses Enter: the box toggles the mode
SHIFT_TAB = "\x1b[Z"
MODE_ON, MODE_OFF = "AK-47 · no blockers", "Mode: normal"
FROM = {"project": "from this project", "default": "from the machine default", "run": "from this run (ak --47)"}
NEXT = {"off": "⇧Tab: 47 here", "project": "⇧Tab: 47 everywhere", "default": "⇧Tab: back to normal",
        "run": "ends with this run"}
POLL = 2.0            # seconds between checks for a mode changed elsewhere (ak config set, another box)


def mode(root: Path, env=None) -> tuple[bool, str]:
    """(47 mode on, where from: run | project | default), as guard.mode47_on decides it."""
    from agentrykit import guard, util
    env = os.environ if env is None else env
    if guard.mode47_run_token_ok(env.get(guard.MODE47_ENV, "")):
        return True, "run"
    own = guard.mode47_owner()
    pid = guard.project_id(util.git_common_root(root) or Path(root))
    if pid in own:
        return own[pid] is True, "project"
    return own.get(guard.MODE47_DEFAULT) is True, "default"


def mode_lines(state: tuple[bool, str]) -> list[str]:
    on, src = state
    nxt = src if on or src == "run" else "off"
    return [MODE_ON if on else MODE_OFF, FROM[src], NEXT[nxt]]


def toggle(root: Path, env=None) -> str:
    """Shift+Tab: the next mode. Returns why it did not change, or ""."""
    from agentrykit import owner, ownerstate
    on, src = mode(root, env)
    if src == "run":
        return "47 mode is on for this run (ak --47); it ends with the run."
    if not on:
        why = owner.mode47_on_refusal(root)
        if why is None:
            ownerstate.set_mode47(root, True)
    elif src == "project":
        why = owner.mode47_on_refusal(None)
        if why is None:
            ownerstate.set_mode47(None, True)
            ownerstate.set_mode47(root, None)
    else:
        why = owner.refusal("turning 47 mode off", root=root)
        if why is None:
            ownerstate.set_mode47(None, None)
    return why or ""


def submit(root: Path, cfg: dict, text: str, *, deliver=None) -> str:
    """File one task. Returns the line to show above the next prompt."""
    from agentrykit import board as B
    from agentrykit import cockpit, inbox
    from agentrykit import roles as R
    text = " ".join(text.split())
    board = B.board_for(root)
    if cockpit.lead_enabled(cfg):
        item = inbox.Inbox(board).add(text, by=B.human())
        if deliver is None:
            from agentrykit.watcher import deliver
        deliver(root, cfg, f"{B.human()} just added a task to the inbox ({item['id']}): {text} -- turn it into a "
                           f"ticket (route the inbox item to it), route it, and get it started.")
        return ADDED.format(who="Your " + ("Assistant" if R.top_role(cfg) == "assistant" else "Manager"))
    roles = list(cfg.get("roles") or {})
    role = "developer" if "developer" in roles or not roles else roles[0]
    t = board.add(role, text[:120], text if len(text) > 120 else "", source="task box", by=B.human())
    return FILED.format(tid=B.shown(t["id"], board.key))


def run(root: Path, cfg: dict, inp=input, out=None) -> int:
    """The box until Ctrl-C or Ctrl-D. `inp` and `out` are for tests."""
    out = out or sys.stdout
    try:
        import readline
        readline.parse_and_bind("set disable-completion on")
        readline.parse_and_bind("set bell-style none")
    except Exception:  # noqa: BLE001 - no readline: plain input still works
        readline = None
    colour = out.isatty() if hasattr(out, "isatty") else False
    if colour:
        term.mark_view()
    msg = ""
    shown = None
    prompt = f"\x01\x1b[1;38;5;208m\x02{PROMPT.rstrip()}\x01\x1b[0m\x02 " if colour else PROMPT

    def head() -> None:
        """Clear the box, then the last message, the mode and the hint, each cut to the pane's width."""
        nonlocal shown
        w = shutil.get_terminal_size((80, 24)).columns
        out.write("\x1b[H\x1b[2J\x1b[3J" if colour else "")
        if msg:
            out.write((term.clip(msg, w) if colour else msg) + "\n")
        shown = mode(root)
        top, src, nxt = mode_lines(shown)
        if colour:
            top = f"\x1b[1;31m{term.clip(top, w)}\x1b[0m" if shown[0] else f"\x1b[32m{term.clip(top, w)}\x1b[0m"
            src, nxt = term.clip(src, w), f"\x1b[2m{term.clip(nxt, w)}\x1b[0m"
        out.write(f"{top}\n{src}\n{nxt}\n")
        out.write((f"\x1b[2m{term.clip(HINT, w)}\x1b[0m" if colour else HINT) + "\n")
        out.flush()
        if colour:
            term.scrub()         # the box keeps no scrollback of old messages

    def resized(*_) -> None:
        """The pane changed size while typing: redraw the box and keep what was typed, cursor and all."""
        head()
        pane = os.environ.get("TMUX_PANE")
        if pane:   # readline redraws its own line when this key arrives (it is bound below)
            subprocess.run(["tmux", "-u", "send-keys", "-t", pane, "-l", REDRAW], capture_output=True, check=False)
        else:
            out.write(prompt.replace("\x01", "").replace("\x02", "") + readline.get_line_buffer())
            out.flush()

    def changed(*_) -> None:
        """The mode was changed elsewhere: repaint."""
        try:
            if mode(root) != shown:
                resized()
        except Exception:  # noqa: BLE001 - an unreadable switch file now; the next tick tries again
            pass

    old_handler = old_alarm = None
    if colour and readline is not None and hasattr(signal, "SIGWINCH"):
        readline.parse_and_bind(f'"{REDRAW.replace(chr(27), chr(92) + "e")}": redraw-current-line')
        readline.parse_and_bind(f'"{SHIFT_TAB.replace(chr(27), chr(92) + "e")}": "\\C-e{MARK}\\n"')
        old_handler = signal.signal(signal.SIGWINCH, resized)
        old_alarm = signal.signal(signal.SIGALRM, changed)
        signal.setitimer(signal.ITIMER_REAL, POLL, POLL)
    try:
        while True:
            head()
            try:
                text = inp(prompt)
            except (EOFError, KeyboardInterrupt):
                out.write("\n")
                return 0
            if text.endswith(MARK):     # Shift+Tab: toggle, and give back what was typed
                typed = text[:-len(MARK)]
                if readline is not None:
                    n = readline.get_current_history_length()
                    if n and readline.get_history_item(n) == text:
                        readline.remove_history_item(n - 1)
                    if typed:
                        def refill(t=typed) -> None:
                            readline.insert_text(t)
                            readline.set_startup_hook(None)
                        readline.set_startup_hook(refill)
                try:
                    why = toggle(root)
                except Exception as e:  # noqa: BLE001 - the box keeps running
                    why = str(e).splitlines()[0][:60] if str(e) else type(e).__name__
                msg = (f"\x1b[31m{why}\x1b[0m" if colour else why) if why else ""
                continue
            if not text.strip():
                msg = ""
                continue
            try:
                done = submit(root, cfg, text)
                msg = f"\x1b[32m{done}\x1b[0m" if colour else done
            except Exception as e:  # noqa: BLE001 - the box keeps running; the text stays in history for ↑
                err = str(e).splitlines()[0][:60] if str(e) else type(e).__name__
                msg = f"\x1b[31m{FAILED.format(err=err)}\x1b[0m" if colour else FAILED.format(err=err)
                if readline is not None:
                    readline.add_history(text)
    finally:
        if old_handler is not None:
            signal.signal(signal.SIGWINCH, old_handler)
        if old_alarm is not None:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, old_alarm)


def _cmd(a) -> int:
    from agentrykit import board as B
    root = B.project_root()
    return run(root, B.kit_config(root))
