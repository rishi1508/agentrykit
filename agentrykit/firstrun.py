"""`ak setup`: the first run on a machine. Checks what is installed, asks two names, says which add-ons are on.

Needed: git, Python, tmux, Claude Code and one signed-in Claude login. Nothing else: the Ardia browser, Slack alerts and the phone watcher are add-ons, off until someone turns them on. Safe to run again:
it asks only what is not answered yet and changes nothing else. `--check` asks and writes nothing.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from . import util


def tools(run=None) -> list[tuple[bool, str, str]]:
    """[(ok, name, what was found or how to get it)] for everything a first run needs."""
    from . import doctor as D
    from . import login
    run = run or util.run
    py = sys.version_info[:2]
    rows = [(py >= D.NEEDS_PY, "python", D._fmt_ver(py) + ("" if py >= D.NEEDS_PY else
                                                          f"; needs {D._fmt_ver(D.NEEDS_PY)} or newer"))]
    for name, need, cmd in (("git", D.NEEDS_GIT, ["git", "--version"]), ("tmux", D.NEEDS_TMUX, ["tmux", "-V"])):
        r = run(cmd)
        v = D._ver(r.stdout) if r.returncode == 0 else ()
        rows.append((bool(v) and v >= need, name, D._fmt_ver(v) if v and v >= need else
                     f"{D._fmt_ver(v) + ' found' if v else 'not found'}; needs {D._fmt_ver(need)} or newer: "
                     f"apt install {name} / brew install {name}"))
    r = run(["claude", "--version"], timeout=30)
    if r.returncode != 0:
        return rows + [(False, "claude", "Claude Code not found: https://code.claude.com/docs/en/setup")]
    rows.append((True, "claude", r.stdout.strip()))
    state, detail = login.status(run=run)
    rows.append((state != "out", "claude login", detail if state != "out" else f"{detail}: {login.how()}"))
    return rows


def addons() -> list[tuple[str, bool, str]]:
    """[(name, on, one line)]: what is optional, whether it is on here, and how to turn it on."""
    from . import home as H
    from . import logins
    from . import profile as P
    from . import registry as R
    home = H.home_dir()
    phones = home / "phone-watch" / "devices.json"
    return [
        *logins.get().setup_rows(P.load()),
        ("Ardia browser", R.home_value("browser") == "ardia", "chats browse with Ardia only"
         if R.home_value("browser") == "ardia" else
         "chats use the browser tools your Claude Code has; to use Ardia: `ak setup --browser ardia`"),
        ("Slack alerts", (home / "slack-outbox").is_dir(), "alerts are queued for your Slack bridge"
         if (home / "slack-outbox").is_dir() else
         "alerts stay in Home and its log; the bridge is a separate program (docs/ADDONS.md)"),
        ("phone watcher", phones.is_file(), "phones are listed" if phones.is_file() else
         "tells chats when a test phone is on USB: docs/ADDONS.md"),
    ]


def guess_owner() -> str:
    from . import detect
    f = detect.detect_owner(Path.home())
    return "" if f.value == "the owner" else str(f.value)


def ask_owner(read, out) -> str:
    """Your name, for the chats to call you by; "" keeps "the owner"."""
    from . import home as H
    guess = guess_owner()
    while True:
        try:
            got = read(f"What should the assistant call you? [{guess or 'the owner'}] ").strip() or guess
            return H.check_name(got) if got else ""
        except EOFError:
            return guess
        except ValueError as e:
            out(str(e))


def one_login() -> str:
    """The signed-in login to offer when none is chosen yet: the current one (CLAUDE_CONFIG_DIR, else ~/.claude).
    "" = none."""
    from . import account as A
    from . import login
    from . import logins
    from . import profile as P
    prof = P.load()
    d = os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude"
    if A.configured(prof) or not logins.get().may_use(prof, d):
        return ""
    return d if login.status(os.environ.get("CLAUDE_CONFIG_DIR", ""))[0] == "in" else ""


def choose_login(ask: bool) -> str:
    """No chat runs on a login nobody chose, so a person with one login says yes to it here, once."""
    from . import logins
    from . import profile as P
    d = one_login()
    if not d:
        return ""
    if ask:
        try:
            got = input(f"Run the chats on this Claude login ({d})? They use its plan. [Y/n] ").strip().lower()
        except EOFError:
            got = "n"
        if got not in ("", "y", "yes"):
            return ""
    prof = P.load()
    logins.get().store_login(prof, d)
    P.save(prof)
    return d


def fill_projects() -> list[str]:
    """`ak init` copies the login into the project once, so a project set up before the sign-in has none and no chat
    of it can start: give it the profile's. One that names a login keeps it. Returns the projects' names."""
    from . import account as A
    from . import config as C
    from . import logins
    from . import profile as P
    from . import registry as R
    prof, where, done = P.load(), {}, []
    logins.get().store_login(where, "")                  # which keys hold a login
    for p in R.load():
        try:
            if p.missing or A.configured(C.load(p.root).data):
                continue
            for sec, body in where.items():
                for k in body:
                    v = prof[sec][k]
                    C.set_key(p.root, f"{sec}.{k}", v if isinstance(v, str) else json.dumps(v))
            done.append(p.name)
        except (OSError, KeyError, C.ConfigError) as e:
            print(f"ak setup: {p.name}: {e}", file=sys.stderr)
    return done


def _cmd(a) -> int:
    from . import account as A
    from . import config as C
    from . import home as H
    from . import profile as P
    from . import registry as R
    rows = tools()
    for ok, name, text in rows:
        print(f"{'ok  ' if ok else 'NEED'}  {name:<13} {text}")
    bad = [name for ok, name, _ in rows if not ok]
    if a.browser is not None and not a.check:
        try:
            R.set_home("browser", "" if a.browser == "none" else a.browser)
        except R.RegistryError as e:
            print(f"ak setup: {e}", file=sys.stderr)
            return 2
    if not a.check:
        ask = sys.stdin.isatty() and not a.yes
        prof = P.load()
        if a.owner or not (prof.get("project") or {}).get("owner"):
            try:
                who = H.check_name(a.owner) if a.owner else ask_owner(input, print) if ask else guess_owner()
            except ValueError as e:
                print(f"ak setup: {e}", file=sys.stderr)
                return 2
            if who:
                C._set_in(prof, "project.owner", who)
                P.save(prof)
        if a.assistant:
            try:
                H.set_name(a.assistant)
            except ValueError as e:
                print(f"ak setup: {e}", file=sys.stderr)
                return 2
        elif not H.assistant_name():
            H.ask_name() if ask else H.set_name(H.DEFAULT_NAME)
        choose_login(ask)
        dirs = A.configured(P.load())
        if dirs:
            print(f"\nThe chats run on: {', '.join(dirs)}")
            for name in fill_projects():
                print(f"  {name} was set up before you signed in: it now uses this login too")
        elif not bad:
            bad.append("a Claude login for the chats (docs/ADDONS.md)")
        print(f"\nYou are {H.owner_name()}; your assistant is {H.assistant_name()}.")
    print("\nAdd-ons (all optional):")
    for name, on, text in addons():
        print(f"{'on  ' if on else 'off '}  {name:<20} {text}")
    if bad:
        print(f"\nNot ready yet: {', '.join(bad)}. Fix the NEED lines above, then run `ak setup` again.")
        return 1
    print("\nReady. Next:\n  cd <your git repo> && ak init     set up a project"
          "\n  ak home                           open Home, the chat over all your projects")
    return 0


def register(sub) -> None:
    p = sub.add_parser("setup", help="first run: check the tools, ask two names, list add-ons")
    p.add_argument("--check", action="store_true", help="only look; ask and change nothing")
    p.add_argument("--yes", action="store_true", help="ask nothing: your git name, and an assistant called Assistant")
    p.add_argument("--owner", metavar="<name>", help="what the chats call you")
    p.add_argument("--assistant", metavar="<name>", help="what your assistant is called")
    p.add_argument("--browser", choices=("none", "ardia"), help="the browser add-on (default none)")
    p.set_defaults(func=_cmd)
