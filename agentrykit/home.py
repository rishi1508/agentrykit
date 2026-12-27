"""Home: the machine-wide main chat and its side pane.

    ak home [up] [--no-attach]   # also `ak` with no command in your home folder (~)
    ak home rename <name>        # the main chat's name; also typed into the live chat as /rename
    ak home down                 # close the Home session, the ticker and the web server
    ak home panel [--watch N]   # Home's side pane: needs you, working now, Claude left (homepanel.py)
    ak home say "<msg>" [--from <source>] [--urgent]   # a message for the main chat: typed when quiet, else queued

First run asks "What should I call your assistant?" and stores `[home] assistant_name` in projects.toml.
The tmux session `agentrykit-home` has one window `main`: the main chat (role `main`, cwd _home/) on the
left, the side pane on the right. Other modules add `ak home <x>` subcommands
with `register_home(hsub)`; `ensure_running() -> str` runs on `ak home`, `stop() -> str` on `ak home down`
(agentrykit.home_tick: the ticker, agentrykit.web: the web page).
"""
from __future__ import annotations

import argparse
import importlib
import json
import os
import shutil
import sys
from pathlib import Path

from agentrykit import launch as L
from agentrykit import registry as R
from agentrykit import util as U

SESSION = "agentrykit-home"
DEFAULT_NAME = "Assistant"
HOOKED = ("agentrykit.home_tick", "agentrykit.asks", "agentrykit.web", "agentrykit.boot", "agentrykit.digest")


def home_dir() -> Path:
    """_home/ in the kit's state dir; inside the Home session AGENTRYKIT_HOME pins it."""
    if os.environ.get("AGENTRYKIT_HOME"):
        return Path(os.environ["AGENTRYKIT_HOME"])
    from agentrykit import projects
    return projects.home_dir()


# ---------------------------------------------------------------- the name
def assistant_name() -> str:
    try:
        return str(R.home().get("assistant_name") or "").strip()
    except R.RegistryError:
        return ""


def check_name(name: str) -> str:
    name = " ".join(str(name).split())
    if not name or len(name) > 40 or any(c in name for c in "\"\\/`$"):
        raise ValueError("the name is one short line (at most 40 characters, no quotes, slashes or $)")
    return name


def owner_name() -> str:
    """What the chats call the person: the profile's project.owner (`ak setup` asks), else "the owner"."""
    from agentrykit import profile
    return str((profile.load().get("project") or {}).get("owner") or "the owner")


def own_rules() -> str:
    """The person's own words for this chat, ~/.config/agentrykit/roles/main.md: added after the shipped brief,
    never in the kit's repo. "" without the file."""
    from agentrykit import roles
    f = roles.user_role_path("main")
    return f.read_text().strip() if f.is_file() else ""


def set_name(name: str) -> str:
    return R.set_home("assistant_name", check_name(name))


def ask_name(read=None, out=None) -> str:
    """First run: ask once; Enter keeps the default."""
    read, out = read or input, out or print
    while True:
        try:
            got = read(f"What should I call your assistant? [{DEFAULT_NAME}] ").strip()
        except EOFError:
            got = ""
        try:
            return set_name(got or DEFAULT_NAME)
        except ValueError as e:
            out(str(e))


# ---------------------------------------------------------------- the main chat
def agent_text(name: str, model: str = "opus", effort: str = "medium") -> str:
    from agentrykit import roles
    owner = owner_name()
    ctx = {"name": name, "owner": owner, "approvals": ", ".join(roles.DEFAULT_APPROVALS), **roles.machine_context()}
    body = roles.render(roles.template("main"), ctx).strip()
    mine = own_rules()
    if mine:
        body += f"\n\n## {owner}'s own rules\n{mine}"
    return (f"---\nname: agentrykit-main\ndescription: {name}: the machine-wide Personal Assistant over every project\n"
            f"model: {model}\neffort: {effort}\n---\n\n{body}\n")


def _hooks(fn: str) -> list:
    out = []
    for mod in HOOKED:
        try:
            m = importlib.import_module(mod)
        except ModuleNotFoundError as e:
            if e.name == mod:
                continue
            raise
        f = getattr(m, fn, None)
        if f:
            out.append(f)
    return out


def _env() -> list[str]:
    env = {"PYTHONPATH": L._kit_pythonpath(), "AGENTRYKIT_HOME": str(home_dir())}
    if os.environ.get("CLAUDE_CONFIG_DIR"):
        env["CLAUDE_CONFIG_DIR"] = os.environ["CLAUDE_CONFIG_DIR"]
    for k in ("AGENTRYKIT_REGISTRY", "AGENTRYKIT_PROFILE", "XDG_CONFIG_HOME"):
        if os.environ.get(k):
            env[k] = os.environ[k]
    env.update(L.mode47_env())
    env.update(L.utf8_env())
    return [x for k, v in env.items() for x in ("-e", f"{k}={v}")]


def has_session() -> bool:
    # by its own name: a cfg named "home" maps to agentrykit-home-project, the name a *project* "home" gets
    return bool(shutil.which("tmux")) and L._has(SESSION)


def up(read=None, out=None) -> list[str]:
    """Ask the name on first run, create the session if missing, start the ticker and web server."""
    did = []
    name = assistant_name()
    if not name:
        name = ask_name(read, out)
        did.append(f"your assistant is {name} (`ak home rename <name>` to change it)")
    home = home_dir()
    home.mkdir(parents=True, exist_ok=True)
    created = not has_session()
    if created:
        py = [sys.executable, "-m", "agentrykit"]
        # as wide as the terminal it opens in (else as last time), so the side pane gets exactly the width it was left at
        from agentrykit import homepanel
        kept = homepanel.saved_size()
        cols, rows = shutil.get_terminal_size((0, 0)) if sys.stdout.isatty() else (0, 0)
        cols, rows = cols or kept.get("window", 0), rows or kept.get("height", 0)
        size = ["-x", str(cols), "-y", str(rows)] if cols and rows else []
        side = str(kept["width"]) if kept and kept["width"] <= (cols or 80) - 40 else "30%"
        pane = L.tmux("new-session", "-d", *size, "-s", SESSION, "-n", "main", "-c", str(home), "-P", "-F", "#{pane_id}",
                      *_env(), *py, "launch", "main", "--here").strip()
        L.tmux("split-window", "-h", "-d", "-l", side, "-t", pane, "-c", str(home), *_env(),
               *py, "home", "panel", "--watch", "5")
        L.tmux("select-pane", "-t", pane, check=False)
        L.own_session(SESSION, name)
        did.append(f"created tmux session {SESSION} ({name} and its side pane)")
    if has_session() and L.ensure_status_window(SESSION, home, _env(), home=True):
        did.append("status tab is open (Alt+2)")
    for f in _hooks("ensure_running"):
        line = f()
        if line:
            did.append(line)
    if created:                      # Home just started: put the page in front of a person
        for f in _hooks("open_page"):
            line = f()
            if line:
                did.append(line)
    return did


def attach() -> int:
    if has_session():   # a session an older version made: give it this name, not whatever ~/.tmux.conf says
        L.own_session(SESSION, assistant_name() or "Home")
        L.ensure_status_window(SESSION, home_dir(), _env(), home=True)
    if os.environ.get("TMUX"):
        L.tmux("switch-client", "-t", f"={SESSION}", check=False)
        return 0
    os.execvp("tmux", L.attach_argv(f"={SESSION}"))
    return 0


def down() -> list[str]:
    did = []
    for f in _hooks("stop"):
        line = f()
        if line:
            did.append(line)
    if has_session():
        L.tmux("kill-session", "-t", f"={SESSION}")
        did.append(f"closed {SESSION}")
    else:
        did.append("Home is not running")
    return did


def rename(new: str) -> list[str]:
    name = set_name(new)
    did = [f"your assistant is now {name}"]
    if has_session():
        target = f"={SESSION}:main.0"
        from agentrykit import watcher as W
        why = W.type_message(target, f"/rename {name}", owner_asked=True)     # checked typing
        did.append("renamed the live chat" if not why else f"the live chat keeps its name for now ({why}); "
                   f"type /rename {name} there")
    return did


# ---------------------------------------------------------------- `ak` with no command
def launch_main(message: str = "") -> int:
    """`ak launch main --here [--message-file F]`: exec the main chat in this terminal (no project, cwd _home/)."""
    import shutil
    name = assistant_name() or DEFAULT_NAME
    home = home_dir()
    argv, env = L.build_home_command(home, name, agent_text(name), chat=True, message=message)
    if not shutil.which("claude"):
        raise L.LaunchError("claude is not on PATH")
    L.pretrust(home, env)
    os.chdir(home)
    from agentrykit import logins
    logins.get().chat_starting(os.environ.get("TMUX_PANE", ""))
    os.execvpe("claude", argv, env)
    return 0


# ---------------------------------------------------------------- ak home say
OUTBOX_KEY, OUTBOX_ROLE = "_main", "main"     # _home/outbox/_main/main: the machine ticker drains it into Home
# a message reaches Home's chat with no delay. Home waits for 1 s of owner quiet (project
# chats: 20 s) and looks at the input line twice 0.3 s apart (project chats: 3 s); a draft is still never typed over.
QUIET_CFG = {"watch": {"owner_quiet_s": 1, "quiet_gap_s": 0.3}}


def log_say(entry: dict) -> None:
    """One line per message for Home's main chat, in _home/logs/home-say.jsonl (the projects' _audit format)."""
    from agentrykit import projects as PJ
    f = PJ.home_dir() / "logs" / "home-say.jsonl"
    f.parent.mkdir(parents=True, exist_ok=True)
    with U.file_lock(f.with_suffix(".lock")):
        with f.open("a") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n")


def say(text: str, source: str | None = None, urgent: bool = False) -> str:
    """Send `text` to Home's main chat, the way `ak projects say` sends to a top chat. Returns "typed" or
    "queued: <why>". Anything already queued goes first: then this one is queued behind it. `urgent`: it
    goes before what is queued, and is tried again here for a while (projects.urgent)."""
    import re
    from agentrykit import _ccommon as K
    from agentrykit import projects as PJ
    from agentrykit import chatpane as CP
    from agentrykit import watcher as W
    raw = text                                              # a NEEDS line ends where its line ends
    text = re.sub(r"\s*[\r\n]+\s*", " ", text).strip()      # one line: a carriage return would submit half of it
    if not text:
        raise PJ.ActError("an empty message")
    by = (source or "").strip() or PJ.signer()
    from agentrykit import asks
    key = asks.origin()[0]

    def log(after: dict) -> None:
        log_say({"at": K.iso(), "by": by, "verb": "say", "args": [OUTBOX_ROLE, text], "ticket": "", "before": None,
                 "after": after, "key": key})
        asks.said(key, raw)             # which of Home's messages it answers, and what it needs
    if urgent:
        def live() -> str:
            pane = CP.home_pane()
            return pane["pane"] if pane and not pane["dead"] else ""
        why = PJ.urgent(OUTBOX_KEY, OUTBOX_ROLE, by, text, live,
                        lambda f: log({"delivered": "queued", "where": str(f), "urgent": True}), cfg=QUIET_CFG)
        return f"queued: {why}" if why else "typed"
    box = PJ.home_dir() / "outbox" / OUTBOX_KEY
    box.mkdir(parents=True, exist_ok=True)
    with K.file_lock(box / ".lock"):
        f = box / OUTBOX_ROLE
        pane = CP.home_pane()
        if f.is_file() and f.read_text().strip():
            why = "older messages are waiting"
        elif not pane or pane["dead"]:
            why = "the Home chat is not running"
        else:
            why = W.type_message(pane["pane"], f"[{by}] {text}", cfg=QUIET_CFG)
        if why:
            with f.open("a") as fh:
                rec = {"at": K.iso(), "by": by, "text": text}
                if W.may_hold_ours(why):      # ours may sit on the line: later Enter only, never retyped
                    rec["pending"] = True
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    after = {"delivered": "queued", "where": str(f), "why": why} if why else {"delivered": "typed", "where": pane["pane"]}
    log(after)
    return f"queued: {why}" if why else "typed"


def _cmd_say(a) -> int:
    from agentrykit import projects as PJ
    try:
        how = say(a.message, a.source, a.urgent)
    except (PJ.ActError, OSError) as e:
        print(f"ak home say: not sent: {e}", file=sys.stderr)
        return 2
    print("typed into the Home chat" if how == "typed" else
          f"queued; {assistant_name() or DEFAULT_NAME} gets it on a later pass of the machine ticker ({how.split(': ', 1)[1]})")
    return 0


# ---------------------------------------------------------------- the ticker's files (the side pane reads them: homepanel.py)
def _read_json(name: str) -> dict | None:
    try:
        data = json.loads((home_dir() / name).read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


# ---------------------------------------------------------------- CLI
def _has_terminal() -> bool:
    return bool(os.environ.get("TMUX")) or (sys.stdin.isatty() and sys.stdout.isatty())


def _cmd(a) -> int:
    try:
        if a.action == "up" and not a.no_attach and not _has_terminal():
            # checked before anything starts: a failed attach must not leave a ticker, a web page and a chat behind
            print("ak home: there is no terminal to open Home in, so nothing was started.\n"
                  "  `ak home up --no-attach` starts it in the background", file=sys.stderr)
            return 2
        if a.action == "down":
            lines = down()
        elif a.action == "rename":
            lines = rename(a.name)
        else:
            lines = up()
        for line in lines:
            print(line)
        if a.action == "up" and not a.no_attach:
            return attach()
        return 0
    except (L.LaunchError, R.RegistryError, ValueError) as e:
        print(f"ak home: {e}", file=sys.stderr)
        return 2


def _cmd_panel(a) -> int:
    from agentrykit import homepanel
    return homepanel.run(a.watch, part="usage" if a.which == "usage" else "")


def run_default() -> int:
    """Open Home: what bare `ak` does in the home folder."""
    import argparse
    return _cmd(argparse.Namespace(action="up", no_attach=False))


def set_up_root(here: Path) -> Path | None:
    """The folder `agentrykit init` set up that holds `here`: the nearest ancestor with .agentrykit/config.toml,
    else the main checkout of the repo `here` is a worktree of, when that one is set up."""
    for d in (here, *here.parents):
        if U.config_path(d).is_file():
            return d
    main = U.git_common_root(here)
    return main if main and U.config_path(main).is_file() else None


def launch_rule(cwd: str | os.PathLike | None = None) -> tuple[str, Path | None]:
    """Bare `ak`/`agentrykit` by folder (launch rule): ("home", None) in the home folder; ("project", root) in a
    set-up project or any folder inside it; ("not-set-up", None) in another git repo; ("not-git", None) elsewhere."""
    here = Path(cwd or Path.cwd()).resolve()
    if here == Path.home().resolve():
        return "home", None
    root = set_up_root(here)
    if root:
        return "project", root
    return ("not-set-up" if U.git_toplevel(here) else "not-git"), None


def not_set_up_text(kind: str, prog: str = "agentrykit") -> str:
    """What bare `ak` says in a folder AgentryKit does not know; it starts nothing."""
    out = ["This folder isn't in AgentryKit yet, so nothing was started."]
    if kind == "not-git":
        out += ["It isn't a git repo either. Make it one first:", "  git init", ""]
    out += ["Set it up here:",
            "  agentrykit init          asks at most two questions",
            "  agentrykit init --yes    takes every default, asks nothing",
            "",
            "init looks at the repo (stack, test and build commands, the merge gate), writes .agentrykit/ with",
            "the settings and roles, commits it, and adds the project to your list. It is safe to re-run.",
            f"After that, `{prog}` in this folder (or any folder inside it) opens its cockpit.",
            "",
            f"For the overall view of all your projects, run `{prog}` from your home folder (cd ~)."]
    return "\n".join(out)


def run_bare(prog: str = "agentrykit") -> int:
    """`ak`/`agentrykit` with no command, typed in a terminal: Home, the project's cockpit, or how to set up."""
    kind, root = launch_rule()
    if kind == "home":
        return run_default()
    if kind == "project":
        import argparse
        from . import cockpit
        os.environ["AGENTRYKIT_ROOT"] = str(root)     # the set-up folder, even from a subfolder or a worktree
        return cockpit._cmd(argparse.Namespace(action="up", no_attach=False))
    print(not_set_up_text(kind, prog))
    return 1


def home_subparsers(sub):
    """Get or create the shared `ak home` verb group (same contract as web.home_subparsers), so the
    session, the ticker and the web page can register in any module order."""
    p = sub.choices.get("home") if hasattr(sub, "choices") else None
    if p is None:
        p = sub.add_parser("home", help="the main chat over every project + their status (also bare `ak` in ~)")
    for act in p._actions:
        if act.__class__.__name__ == "_SubParsersAction":
            return p, act
    return p, p.add_subparsers(dest="home_cmd", metavar="<verb>")


def register(sub) -> None:
    p, hs = home_subparsers(sub)
    p.set_defaults(func=_cmd, action="up", no_attach=False)
    q = hs.add_parser("up", help="open Home (default)")
    q.add_argument("--no-attach", action="store_true")
    q.set_defaults(func=_cmd, action="up")
    q = hs.add_parser("down", help="close Home, the ticker and the web page")
    q.set_defaults(func=_cmd, action="down")
    q = hs.add_parser("rename", help="rename your assistant (the live chat too)")
    q.add_argument("name")
    q.set_defaults(func=_cmd, action="rename")
    q = hs.add_parser("panel", help="what Home's side pane shows: what needs you, what is happening, how much Claude is left, how busy the computer is")
    q.add_argument("which", nargs="?", choices=("projects", "usage"),        # projects: an older Home's pane
                   help="usage: only how much Claude is left and how busy the computer is (the pane under every project's board)")
    q.add_argument("--watch", type=float, default=0, help="refresh every N seconds")
    q.set_defaults(func=_cmd_panel)
    q = hs.add_parser("say", help="message the Home chat: typed when it is quiet, else queued for the ticker")
    q.add_argument("message")
    q.add_argument("--from", dest="source", metavar="<source>", help="sign it [<source>] (default: who runs it)")
    q.add_argument("--urgent", action="store_true", help="not typed at once: tried again every few seconds for 30 s, then first in line at the ticker")
    q.set_defaults(func=_cmd_say)
    # a grey Home tab's pane (agentrykit.apex); no help= keeps it out of `ak home --help` (SUPPRESS prints there)
    q = hs.add_parser("placeholder")
    q.add_argument("key")
    q.set_defaults(func=lambda a: importlib.import_module("agentrykit.apex").placeholder(a.key))
    for mod in HOOKED:
        try:
            m = importlib.import_module(mod)
        except ModuleNotFoundError as e:
            if e.name == mod:
                continue
            raise
        reg = getattr(m, "register_home", None)
        if reg:
            reg(hs)
