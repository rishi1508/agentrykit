"""Entry point. Each command module exposes register(subparsers) and owns its own subcommands.

A module that is missing or fails to import is skipped, so parallel work never breaks the CLI.
"""
from __future__ import annotations

import argparse
import importlib
import sys
import textwrap

COMMAND_MODULES = [
    "agentrykit.config", "agentrykit.init_wizard", "agentrykit.detect", "agentrykit.profile", "agentrykit.doctor",
    "agentrykit.uninstall", "agentrykit.up",
    "agentrykit.board", "agentrykit.dispatch", "agentrykit.launch", "agentrykit.cockpit",
    "agentrykit.merge", "agentrykit.slots", "agentrykit.cloud", "agentrykit.worktree", "agentrykit.guard",
    "agentrykit.watcher", "agentrykit.reap", "agentrykit.sweep", "agentrykit.tokens", "agentrykit.roles", "agentrykit.plugins", "agentrykit.do",
    "agentrykit.settings", "agentrykit.toolgrant", "agentrykit.selfupdate", "agentrykit.attach",
    "agentrykit.projects", "agentrykit.home", "agentrykit.trust", "agentrykit.answer", "agentrykit.stop",
    "agentrykit.akd", "agentrykit.strict_setup", "agentrykit.strict_push",
    "agentrykit.importers.board_json", "agentrykit.channel", "agentrykit.kit_import", "agentrykit.watchdogs", "agentrykit.logins",
    "agentrykit.teamfile", "agentrykit.statustab", "agentrykit.load", "agentrykit.firstrun",
]

# which module alone makes a command. `ak <command>` loads only that one: building every command's options took
# 0.4 s of CPU for each call, and the watchers and hooks call `ak` all day. A command that is not here (`lead`, `import`,
# a plugin's) loads everything. tests/test_cli.py holds this list against the whole parser.
ONLY = {c: "agentrykit." + m for m, cmds in {
    "config": "config", "doctor": "doctor", "up": "up down summary status", "dispatch": "dispatch",
    "board": "board add list show set requeue take release", "launch": "launch retire pane-died", "cockpit": "cockpit",
    "merge": "merge freeze", "slots": "slot", "cloud": "cloud", "worktree": "wt", "guard": "guard", "watcher": "watch",
    "reap": "reap", "sweep": "sweep", "tokens": "tokens", "roles": "roles", "do": "do", "settings": "settings",
    "attach": "attach", "projects": "projects", "home": "home", "answer": "answer review", "stop": "stop resume",
    "channel": "channel", "watchdogs": "watchdog", "statustab": "usage statustab", "load": "load",
}.items() for c in cmds.split()}

# `ak --help` in groups: what a person runs, by task; the commands the chats run themselves on one line.
HELP_GROUPS = [
    ("Start and stop", ["init", "up", "down", "stop", "resume", "status", "summary", "load", "home", "do"]),
    ("Tickets", ["add", "list", "show", "set", "answer", "review", "requeue", "take", "release", "board", "attach",
                 "channel"]),
    ("Merge and review", ["merge", "freeze", "push-branch", "deploy", "wt", "tokens"]),
    ("Set up", ["setup", "config", "share", "settings", "profile", "lead", "projects", "roles", "rules", "plugin", "trust", "strict", "doctor", "detect",
                "self-update", "uninstall", "akd", "import", "export"]),
]
AGENT_COMMANDS = ["dispatch", "launch", "retire", "cockpit", "statustab", "usage", "slot", "cloud", "guard", "watch", "watchdog", "reap", "sweep",
                  "tools", "pane-died"]


class _KitParser(argparse.ArgumentParser):
    def format_help(self) -> str:
        sub = getattr(self, "_ak_sub", None)
        if sub is None:
            return super().format_help()
        helps = {a.dest: a.help or "" for a in sub._choices_actions}
        names = list(sub.choices)
        width = max(len(n) for n in names) + 2
        cols = 80          # fixed: the same help in every terminal (and in tests/fixtures/help-base.txt)
        out = [self.format_usage().rstrip(), "", self.description or "", ""]
        seen = set()
        for title, cmds in HELP_GROUPS + [("More", [n for n in names if n not in
                                                    {c for _, g in HELP_GROUPS for c in g} | set(AGENT_COMMANDS)])]:
            cmds = [c for c in cmds if c in sub.choices and c not in seen]
            if not cmds:
                continue
            out.append(f"{title}:")
            for c in cmds:
                seen.add(c)
                out.append(textwrap.fill(helps.get(c, ""), cols, initial_indent=f"  {c.ljust(width)}",
                                         subsequent_indent=" " * (width + 2)))
            out.append("")
        agents = [c for c in AGENT_COMMANDS if c in sub.choices]
        if agents:
            out += [textwrap.fill("Run by the agents themselves (each has --help): " + ", ".join(agents), cols), ""]
        out.append("ak <command> --help shows one command's options.")
        if self.epilog:
            out += ["", self.epilog]
        return "\n".join(out) + "\n"


def build_parser(command: str = "") -> argparse.ArgumentParser:
    """The whole command line, or only `command`'s part of it."""
    p = _KitParser(prog="ak", description="AgentryKit: a team of Claude Code agents on one repo.")
    p.add_argument("--version", action="version", version=f"agentrykit {__import__('agentrykit').__version__}")
    p.add_argument("--47", dest="mode47", action="store_true",
                   help="47 mode for the chats this command starts: no guardrails (owner only, in your own "
                        "terminal; always on: `ak config set launch.mode47 true`)")
    sub = p.add_subparsers(dest="command", metavar="<command>", parser_class=argparse.ArgumentParser)
    p._ak_sub = sub
    only = ONLY.get(command)
    for name in [only] if only else COMMAND_MODULES:
        try:
            mod = importlib.import_module(name)
        except ModuleNotFoundError as e:
            if e.name == name:
                continue
            raise
        reg = getattr(mod, "register", None)
        if reg:
            reg(sub)
    if not only:
        _plugin_commands(p, sub)
    return p


def _plugin_commands(p: argparse.ArgumentParser, sub) -> None:
    """`ak <plugin> ...` for enabled plugins, after the built-ins; nothing without plugins.json."""
    from agentrykit import plugin_api as PA, util
    if PA.plugins_disabled() or not PA.registry_path().is_file():
        return
    added = PA.add_commands(sub, util.find_project_root())
    if added:
        p.formatter_class = argparse.RawDescriptionHelpFormatter
        p.epilog = "plugins:\n" + "\n".join(f"  ak {n} ..." for n in added)


NOT_HERE = "AgentryKit runs on Linux and macOS; on Windows use WSL (https://learn.microsoft.com/windows/wsl/install)"


def _unsupported() -> bool:
    """Windows: the kit needs fcntl, termios and tmux. One clear line, not a ModuleNotFoundError."""
    if sys.platform.startswith("win"):
        return True
    try:
        import fcntl  # noqa: F401
        import termios  # noqa: F401
    except ImportError:
        return True
    return False


def main(argv: list[str] | None = None) -> int:
    if _unsupported():
        print(f"ak: {NOT_HERE}", file=sys.stderr)
        return 1
    from agentrykit import util as _util
    _util.tighten_umask()
    from agentrykit import term as _term
    if _term.needs_ascii() and not isinstance(sys.stdout, _term.AsciiOut):
        sys.stdout, sys.stderr = _term.AsciiOut(sys.stdout), _term.AsciiOut(sys.stderr)
    words = sys.argv[1:] if argv is None else argv
    p = build_parser(words[0] if words else "")
    args, extra = p.parse_known_args(argv)
    if extra:   # words after an option (`ak channel post --from x "text"`) go on the words list where allowed
        if getattr(args, "words_after_options", False) and not any(x.startswith("-") for x in extra):
            args.words = list(args.words or []) + extra
        else:
            p.error("unrecognized arguments: " + " ".join(extra))
    if getattr(args, "mode47", False):
        from agentrykit import owner, ownerstate
        why = owner.refusal("ak --47", allow_in_47=False)
        if why:
            print(f"ak: {why}", file=sys.stderr)
            return 2
        import os
        os.environ["AGENTRYKIT_47"] = ownerstate.new_mode47_run()
        print("ak: 47 mode: no guardrails for the chats this command starts", file=sys.stderr)
    fn = getattr(args, "func", None)
    if not fn:
        if argv is None:      # typed in a terminal: Home in ~, the cockpit in a set-up project, else how to set up
            import os
            from agentrykit import home
            prog = os.path.basename(sys.argv[0] or "")
            return home.run_bare(prog if prog in ("ak", "agentrykit") else "agentrykit")
        p.print_help()
        # a plain shell has no board pane to press s on: name the command instead
        print("\nChange anything: ak settings, or just ask your Assistant (or Manager).")
        return 0
    from agentrykit import config as C
    try:
        return int(fn(args) or 0)
    except C.ConfigError as e:
        if e.path is None:      # not a broken file: the command's own message
            raise
        print(f"ak: {e}\n{C.CONFIG_FIX}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
