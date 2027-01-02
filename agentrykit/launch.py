"""Launch: a fresh `claude` chat per ticket, in its own tmux window of the project's cockpit session.

    ak launch developer --ticket T-3            # new cockpit window (what dispatch does)
    ak launch lead --here                       # exec claude in this terminal
    ak launch developer --ticket T-3 --print    # show the command, start nothing
    ak retire                                   # a worker's last command: its own chat exits, dispatch runs

Every launch:
- renders `.claude/agents/agentrykit-<role>.md` (model, effort, role body) and passes `--agent`;
- passes `--mcp-config <state>/mcp/<role>.json` holding the servers the role names (`[mcp] default` +
  `roles.<role>.mcp`, definitions from `.agentrykit/mcp.json`; none when it names none, since an empty
  config hides the connectors); the login's claude.ai connectors come in too, as in a plain Claude Code session (`roles.<role>.connectors`, default on; sending through them is
  an owner approval, the guard's `messages`). A role with `connectors = false` also gets
  `--strict-mcp-config` (with `launch.strict_mcp`, the default): only its own servers, no connectors;
- keeps slash commands and the skills list on (`launch.slash_commands`, default true; a role may set
  `slash_commands = false`, ~4k tokens saved); a role that lists `skills` always keeps them;
- never passes `--chrome`: browser work goes through Ardia, each chat in its own `AGENT_BROWSER_SESSION`;
- sets `--model/--effort/--autocompact/-n`; `CLAUDE_CONFIG_DIR` is always the agents' own
  login (agentrykit.account: `claude.config_dir`; never ~/.claude by default, never unset; with none chosen the
  start is refused), passed into the tmux window explicitly (a window gets the tmux server's env, not the
  caller's);
- passes the chat's own session id: `--session-id` on its first start, `--resume` after (agentrykit/share.py,
  `launch.resume_chats`): a solo role keeps one chat for good, a requeued ticket's worker resumes its old chat;
- drops inherited Claude session variables, so a chat started from inside another chat is clean;
- puts `<state>/bin` (an `ak` shim, and an `ardia` one that retries Ardia's busy refusal) first on PATH, so the chat finds `ak` on any tmux server;
- passes `--tools=<list>` (`roles.<role>.tools`, else `launch.tools`, else DEFAULT_TOOLS; "all" = every
  built-in tool; the top chat and the lead get Claude's full set unless their own role sets `tools`): Claude Code's full built-in tool set is ~30k tokens of schemas in an interactive start,
  the default list ~13k (measured 43.0k -> 13.1k on 2.1.x);
- pre-trusts the project root in the login's Claude config (`projects[<root>].hasTrustDialogAccepted`,
  the key Claude's own trust dialog writes; worktrees of a trusted repo inherit it), so an unattended
  start never stalls on "trust this folder" (`launch.pretrust`, default on);
- carries the owner's project-MCP decisions (`enabledMcpjsonServers`, `disabledMcpjsonServers`,
  `enableAllProjectMcpServers` from the login's settings.json and the project's settings.local.json) into
  `--settings` when `--setting-sources` leaves those files out, and disables any .mcp.json server the owner
  has not decided on, so a start never stalls on "New MCP server found" (never approves one).

Worker chats of gated roles run in their ticket's worktree; the agent file is written into the chat's
cwd and listed in `<git common dir>/info/exclude`, so it never shows in `git status`.

Permissions (`launch.permission_mode`): bypass-with-guard (default) = `--dangerously-skip-permissions`
only when the kit's guard hook is installed in the project's Claude settings, else
`--permission-mode acceptEdits`; or acceptEdits / default. With bypass, `--settings` carries
`skipDangerousModePermissionPrompt` (flag settings count for it), because the user settings that hold an
earlier acceptance are not read under `--setting-sources project` and the warning would stall every start. Team workers also get
`--setting-sources <launch.setting_sources>` (default project: no personal memory or user settings).

`ak retire` stops only the process this kit started in the caller's own pane (checked by pid and
command line); `ak retire --ticket T-n` (the top chat, the lead, the owner) asks a stuck worker to checkpoint
and closes its kit-started chat. It never kills by pattern.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from agentrykit import procfs
from agentrykit import board as B

CLEAN_ENV = re.compile(r"^(CLAUDECODE|CLAUDE_CODE_\w+|AI_AGENT|CLAUDE_PID|CLAUDE_JOB_DIR|CLAUDE_EFFORT)$")
OPT_TICKET, OPT_ROLE, OPT_ACCOUNT, OPT_NAME, OPT_PID = "@ak_ticket", "@ak_role", "@ak_account", "@ak_name", "@ak_pid"
OPT_ROOT = "@ak_root"          # pane option: the project the chat belongs to (a session option of the same name too)
DEFAULT_TOOLS = "Bash,Read,Edit,Write,Glob,Grep,Agent,ToolSearch,WebFetch,WebSearch,TodoWrite"
SEP = "|;|"  # tmux prints tabs as "_", so fields are split on a printable marker


class LaunchError(Exception):
    pass


# ---------------------------------------------------------------- tmux
def _legacy_session_name(cfg: dict) -> str:
    proj = cfg.get("project", {}).get("name") or "project"
    return "agentrykit-" + re.sub(r"[^A-Za-z0-9_-]+", "-", proj).strip("-")


def session_name(cfg: dict) -> str:
    """`agentrykit-<project key>`: the registry key (folder name + 8 hex of its path) is unique on the machine
    and survives a rename, so two projects whose folders or names match never share a session, and none can
    be `agentrykit-home`. A hand-built cfg with no root falls back to the name."""
    root = cfg.get("project", {}).get("root")
    if root:
        from agentrykit import util
        return "agentrykit-" + re.sub(r"[^A-Za-z0-9_-]+", "-", util.project_id(root))
    name = _legacy_session_name(cfg)
    return name + "-project" if name == "agentrykit-home" else name


def socket_path(env: dict | None = None) -> str:
    """Where tmux puts its default socket: $TMUX_TMPDIR (else /tmp)/tmux-<uid>/default."""
    env = os.environ if env is None else env
    return f"{env.get('TMUX_TMPDIR') or '/tmp'}/tmux-{os.getuid()}/default"


def socket_problem(env: dict | None = None, platform: str | None = None) -> str | None:
    """A socket path is a unix-domain address: sun_path holds 108 bytes on Linux, 104 on macOS (one is the NUL).
    A longer path makes every tmux call fail, so say so plainly and name the fix."""
    path = socket_path(env)
    limit = (104 if (platform or sys.platform) == "darwin" else 108) - 1
    n = len(path.encode())
    if n <= limit:
        return None
    return (f"tmux socket path is {n} bytes, over the {limit}-byte limit ({path}); "
            f"set a shorter TMUX_TMPDIR, e.g. `export TMUX_TMPDIR=$HOME/.cache/tm`")


def kill_private_server(env: dict | None = None) -> bool:
    """Stop the PRIVATE tmux server a test or tool started under its own TMUX_TMPDIR. The kill names that
    socket (-S) and runs without $TMUX, which beats TMUX_TMPDIR inside a pane: a bare kill-server there
    killed the person's cockpit. Refuses (False) when TMUX_TMPDIR is unset or names the default or this pane's server."""
    env = dict(os.environ if env is None else env)
    tmpdir = env.get("TMUX_TMPDIR") or ""
    sock = socket_path(env)
    real = os.path.realpath
    mine = {real(f"/tmp/tmux-{os.getuid()}/default")}
    if env.get("TMUX"):
        mine.add(real(env["TMUX"].split(",")[0]))
    if not tmpdir or real(sock) in mine or not shutil.which("tmux"):
        return False
    clean = {k: v for k, v in env.items() if k not in ("TMUX", "TMUX_PANE")}
    subprocess.run(["tmux", "-u", "-S", sock, "kill-server"], env=clean, capture_output=True)
    return True


def tmux(*args: str, check: bool = True) -> str:
    if not shutil.which("tmux"):
        raise LaunchError("tmux is not installed")
    for i, a in enumerate(args[:-1]):
        if a == "-t" and args[i + 1].strip() in ("", "="):
            # an empty target means "the pane on screen": a lookup that found nothing must not restart or kill it
            if check:
                raise LaunchError(f"tmux {args[0]}: no target")
            return ""
    # -u: without it tmux prints "·" as "_" under a non-UTF-8 locale (LANG=en_IN), so names never compare equal
    for wait in (0.2, 0.5, 1, 0):
        r = subprocess.run(["tmux", "-u", *args], capture_output=True, text=True, encoding="utf-8", errors="replace")
        if args[:1] != ("new-session",) or not r.returncode or "server exited" not in r.stderr:
            break
        time.sleep(wait)        # the last session just ended and its server was still shutting down: no session was made
    if check and r.returncode != 0:
        err = r.stderr.strip() or str(r.returncode)
        if "too long" in err.lower():
            err += f" ({socket_problem() or 'set a shorter TMUX_TMPDIR, e.g. $HOME/.cache/tm'})"
        raise LaunchError(f"tmux {args[0]}: {err}")
    return r.stdout


def locale_is_utf8(env: dict | None = None) -> bool:
    """tmux's own test: the first of LC_ALL, LC_CTYPE, LANG that is set must say UTF-8."""
    env = os.environ if env is None else env
    for k in ("LC_ALL", "LC_CTYPE", "LANG"):
        if env.get(k):
            return bool(re.search(r"utf-?8", env[k], re.I))
    return False


def utf8_env(env: dict | None = None, platform: str | None = None) -> dict[str, str]:
    """What a pane needs so symbols draw (LANG=en_IN has no UTF-8, and tmux then prints every icon as "_").
    Empty when the locale is already UTF-8. Only the character set changes (LC_CTYPE), unless LC_ALL is set
    and would override it; macOS has no C.UTF-8."""
    env = os.environ if env is None else env
    if locale_is_utf8(env):
        return {}
    name = "en_US.UTF-8" if (platform or sys.platform) == "darwin" else "C.UTF-8"
    return {"LC_ALL" if env.get("LC_ALL") else "LC_CTYPE": name}


def attach_argv(target: str) -> list[str]:
    """`tmux -u attach`: -u makes the client draw UTF-8 whatever the locale says."""
    return ["tmux", "-u", "attach", "-t", target]


def own_session(session: str, label: str) -> None:
    """Give a kit session its own look and the settings chats need, ON THE SESSION, so nothing in the user's
    ~/.tmux.conf leaks in (another project's name in the tab title or status bar, its menu script) and no
    other session changes. The tab reads "<label> · <window>". Mouse on (the wheel scrolls; the board pane
    takes it), a long scrollback, and no bell or activity alarm from busy background chats. Two server-wide
    settings Claude Code needs are raised only when still at tmux's defaults: a short Esc wait and extended
    keys (Shift+Enter)."""
    label = label.replace("#", "##")
    t = f"={session}:"     # "=name" alone fails for set-option on tmux 3.4 ("no such session")
    from agentrykit import cockpitbar as CB
    for opt, v in (*CB.session_options(label),
                   ("mouse", "on"), ("history-limit", "100000"),
                   ("bell-action", "none"), ("activity-action", "none"), ("silence-action", "none")):
        tmux("set-option", "-t", t, opt, v, check=False)
    CB.bind_keys()
    esc = tmux("show-options", "-sv", "escape-time", check=False).strip()
    if esc.isdigit() and int(esc) >= 500:
        tmux("set-option", "-s", "escape-time", "10", check=False)
    if tmux("show-options", "-sv", "extended-keys", check=False).strip() == "off":
        tmux("set-option", "-s", "extended-keys", "on", check=False)
        tmux("set-option", "-sa", "terminal-features", ",*:extkeys", check=False)


STATUS_WINDOW = "status"


def ensure_status_window(session: str, cwd: Path, env: list[str], home: bool = False) -> bool:
    """The Status tab (`ak statustab`), right after the session's first window so Alt+2 finds it. True if made."""
    names = tmux("list-windows", "-t", f"={session}", "-F", "#{window_name}", check=False).split()
    if not names or STATUS_WINDOW in names:
        return False
    tmux("new-window", "-d", "-a", "-t", f"={session}:^", "-n", STATUS_WINDOW, "-c", str(cwd), *env,
         sys.executable, "-m", "agentrykit", "statustab", *(["--home"] if home else []), check=False)
    return True


def project_label(cfg: dict) -> str:
    p = cfg.get("project", {})
    return str(p.get("name") or (Path(p["root"]).name if p.get("root") else "") or "project")


def kill_session(session: str, check: bool = True) -> str:
    """kill-session, and with it the session's windows that are linked into another session too (Home links every
    running project's home window): tmux would leave such a window alive there, chats and all."""
    rows = tmux("list-windows", "-t", f"={session}", "-F", "#{window_id} #{window_linked}", check=False)
    for ln in rows.splitlines():
        wid, _, linked = ln.partition(" ")
        if linked == "1":
            tmux("kill-window", "-t", f"={session}:{wid}", check=False)   # kill-window removes it everywhere
            if not _has(session):                      # that was its last window: the session went with it
                return ""
    return tmux("kill-session", "-t", f"={session}", check=check)


def _has(session: str) -> bool:
    return subprocess.run(["tmux", "-u", "has-session", "-t", f"={session}"], capture_output=True).returncode == 0


def _adopt_legacy(cfg: dict) -> bool:
    """A cockpit an older version started is named after project.name. Take it over (rename it to the keyed
    name) only when it was opened in this project's folder; another project's session is left alone."""
    from agentrykit import util
    root, old = cfg.get("project", {}).get("root"), _legacy_session_name(cfg)
    if not root or old in (session_name(cfg), "agentrykit-home") or not _has(old):
        return False
    path = tmux("display-message", "-p", "-t", f"={old}:", "#{session_path}", check=False).strip()
    if not path or util.project_id(path) != util.project_id(root):
        return False
    return subprocess.run(["tmux", "-u", "rename-session", "-t", f"={old}", session_name(cfg)],
                          capture_output=True).returncode == 0


def has_session(cfg: dict) -> bool:
    if not shutil.which("tmux"):
        return False
    return _has(session_name(cfg)) or _adopt_legacy(cfg)


_PANE_FMT = SEP.join(["#{pane_id}", "#{pane_pid}", "#{window_name}", "#{" + OPT_TICKET + "}", "#{" + OPT_ROLE + "}",
                       "#{" + OPT_ACCOUNT + "}", "#{" + OPT_NAME + "}"])


def panes(cfg: dict) -> list[dict] | None:
    """Panes of the cockpit session; [] when it isn't running, None when tmux is missing."""
    if not shutil.which("tmux"):
        return None
    if not has_session(cfg):
        return []
    out = tmux("list-panes", "-s", "-t", f"={session_name(cfg)}", "-F",
               _PANE_FMT + SEP + "#{@ak_idle}" + SEP + "#{pane_dead}", check=False)
    rows = []
    for line in out.splitlines():
        f = line.split(SEP)
        # an idle pane only holds an empty role tab open, and a dead one waits for its pane-died hook: no chat
        if len(f) in (7, 8, 9) and f[7:8] != ["1"] and f[8:9] != ["1"]:
            rows.append(dict(zip(("pane", "pid", "window", "ticket", "role", "account", "name"), f[:7])))
    return rows


def parse_panes(rows: list[dict]) -> list[dict]:
    return [r for r in rows if r.get("ticket")]


def _headless_running() -> list[dict]:
    from agentrykit import headless as H
    try:
        return H.running(B.kit_state_dir())
    except Exception:  # noqa: BLE001 - no project here: no headless workers either
        return []


def running_workers(cfg: dict) -> list[dict]:
    """Worker chats: cockpit panes with a ticket, plus live headless runs (`pid:<pid>`)."""
    return parse_panes(panes(cfg) or []) + _headless_running()


def live_panes(cfg: dict) -> set[str] | None:
    """Claim ids still alive. Without tmux no tmux pane can be alive, so only headless runs count."""
    rows = panes(cfg)
    hl = {w["pane"] for w in _headless_running()}
    if rows is None:
        return hl
    return {r["pane"] for r in rows} | hl


def start_worker(root: Path, cfg: dict, role: str, **kw) -> str:
    """Start a worker the way this project runs: a cockpit window, or headless (launch.headless,
    `ak up --headless`, or no tmux). Returns its claim id (pane id or `pid:<pid>`)."""
    from agentrykit import headless as H
    if H.enabled(cfg, B.kit_state_dir(root)):
        return H.start(root, cfg, role, **kw)
    return start_in_cockpit(root, cfg, role, **kw)


# ---------------------------------------------------------------- rendering
def agent_text(root: Path, cfg: dict, role: str, model: str, effort: str) -> str:
    try:
        from agentrykit import roles as R  # owned by module D
        text = R.render_agent(root, role, cfg)
    except (ImportError, AttributeError, FileNotFoundError, OSError):
        text = f"---\nname: agentrykit-{role}\ndescription: {role} role\nmodel: {model}\n---\n\nYou are the {role}.\n"
    # the launch's model/effort win over the template's (a ticket may override them)
    text = re.sub(r"^model:.*$", f"model: {model}", text, count=1, flags=re.M)
    if re.search(r"^effort:", text, flags=re.M):
        text = re.sub(r"^effort:.*$", f"effort: {effort}", text, count=1, flags=re.M)
    else:
        text = text.replace(f"model: {model}\n", f"model: {model}\neffort: {effort}\n", 1)
    return text


def _exclude_agents(cwd: Path) -> None:
    """List .claude/agents/agentrykit-*.md in the repo's info/exclude (shared by every worktree)."""
    r = subprocess.run(["git", "rev-parse", "--git-common-dir"], cwd=cwd, capture_output=True, text=True)
    if r.returncode != 0:
        return
    f = (cwd / r.stdout.strip()).resolve() / "info" / "exclude"
    line = "/.claude/agents/agentrykit-*.md"
    try:
        have = f.read_text() if f.is_file() else ""
        if line not in have.splitlines():
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(have + ("" if not have or have.endswith("\n") else "\n") + line + "\n")
    except OSError:
        pass


def write_agent(root: Path, cfg: dict, role: str, model: str, effort: str, cwd: Path | None = None) -> str:
    cwd = cwd or root
    _exclude_agents(cwd)
    d = cwd / ".claude" / "agents"
    d.mkdir(parents=True, exist_ok=True)
    name = f"agentrykit-{role}"
    p = d / f"{name}.md"
    text = agent_text(root, cfg, role, model, effort)
    if not p.is_file() or p.read_text() != text:
        p.write_text(text)
    return name


def role_mcp_names(cfg: dict, role: str) -> list[str]:
    mcp = cfg.get("mcp", {})
    names = list(mcp.get("default") or [])
    names += list(mcp.get(role) or [])
    names += list(cfg.get("roles", {}).get(role, {}).get("mcp") or [])
    return list(dict.fromkeys(names))


def write_mcp(root: Path, cfg: dict, state: Path, role: str) -> Path:
    names = role_mcp_names(cfg, role)
    src = root / ".agentrykit" / "mcp.json"
    defs = {}
    if src.is_file():
        defs = json.loads(src.read_text()).get("mcpServers", {})
    missing = [n for n in names if n not in defs]
    if missing:
        raise LaunchError(f"MCP server(s) {', '.join(missing)} for {role} are not defined in .agentrykit/mcp.json")
    d = state / "mcp"
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{role}.json"
    p.write_text(json.dumps({"mcpServers": {n: defs[n] for n in names}}, indent=1) + "\n")
    return p


def guard_installed(root: Path) -> bool:
    """The guard's own check, which knows every form of its command (e.g. `ak guard hook`)."""
    from agentrykit import guard
    return guard.installed(root)


def permission_flags(root: Path, cfg: dict) -> list[str]:
    mode = cfg.get("launch", {}).get("permission_mode", "bypass-with-guard")
    if mode == "bypass-with-guard":
        # unattended only behind the guard; without it, fall back to the safer mode (chats may stall on prompts)
        if guard_installed(root):
            from agentrykit import guard
            return ["--dangerously-skip-permissions", "--settings", guard.launch_settings()]
        return ["--permission-mode", "acceptEdits"]
    return ["--permission-mode", "acceptEdits"] if mode == "acceptEdits" else []


def sandbox_settings(cfg: dict, state: Path, cwd: Path, root: Path | None = None, account: str = "",
                     role: str = "") -> dict | None:
    """Claude Code's own OS sandbox for the chat's Bash commands, on by default where it works (the
    *contained* tier, agentrykit/contained.py): no reads of the owner's state or credentials, writes only
    to the chat's cwd, the kit's state and its own git pieces; a command that cannot run inside it fails
    instead of asking to run outside, and `failIfUnavailable` refuses to start the chat rather than run it
    unconfined. Limits (docs/SAFETY.md, "Contained"): it confines Bash only; the Read/Edit/Write tools get
    the same paths as deny rules, under the guard hook and the permission mode."""
    from agentrykit import contained
    return contained.settings(cfg, state, cwd, root, account, role)


def with_settings(argv: list[str], extra: dict) -> list[str]:
    """Merge `extra` into the chat's one --settings JSON (adding the flag when there is none)."""
    if "--settings" in argv:
        i = argv.index("--settings") + 1
        argv = list(argv)
        argv[i] = json.dumps({**json.loads(argv[i]), **extra}, separators=(",", ":"))
        return argv
    return [*argv, "--settings", json.dumps(extra, separators=(",", ":"))]


MCP_APPROVAL_KEYS = ("enabledMcpjsonServers", "disabledMcpjsonServers", "enableAllProjectMcpServers")


def _read_json(p: Path) -> dict:
    try:
        d = json.loads(p.read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def project_mcp_names(cwd: Path) -> list[str]:
    """Servers in the .mcp.json files Claude Code reads for a chat in `cwd` (cwd and its parents)."""
    names: list[str] = []
    for d in [cwd, *cwd.parents]:
        for n in (_read_json(d / ".mcp.json").get("mcpServers") or {}):
            if n not in names:
                names.append(n)
    return names


def mcp_approval_settings(account: str, sources: str, cwd: Path) -> dict:
    """The owner's project-MCP decisions for a chat whose `--setting-sources` leave out the files that hold them: `user` = the login's settings.json, `local` = the project's .claude/settings.local.json. Without
    them every chat in a folder with a .mcp.json stops on "New MCP server found", which nobody answers. A server
    the owner has neither enabled nor disabled is DISABLED for the chat (= "Continue without"), never approved."""
    picked = {s.strip() for s in (sources or "").split(",") if s.strip()}
    if not picked:          # no --setting-sources: Claude Code reads every file itself
        return {}
    if {"user", "local"} <= picked:
        return {}
    # both files, even one the sources read anyway: a server enabled there is decided, never disabled here
    files = [cwd / ".claude" / "settings.json", cwd / ".claude" / "settings.local.json"]
    if account:
        files.append(Path(account).expanduser() / "settings.json")
    enabled: list[str] = []
    disabled: list[str] = []
    allow_all = False
    for f in files:
        s = _read_json(f)
        enabled += [n for n in s.get("enabledMcpjsonServers") or [] if isinstance(n, str) and n not in enabled]
        disabled += [n for n in s.get("disabledMcpjsonServers") or [] if isinstance(n, str) and n not in disabled]
        allow_all = allow_all or s.get("enableAllProjectMcpServers") is True
    if not allow_all:
        disabled += [n for n in project_mcp_names(cwd) if n not in enabled and n not in disabled]
    out: dict = {}
    if enabled:
        out["enabledMcpjsonServers"] = enabled
    if disabled:
        out["disabledMcpjsonServers"] = disabled
    if allow_all:
        out["enableAllProjectMcpServers"] = True
    return out


def connectors_on(cfg: dict, role: str) -> bool:
    """The login's claude.ai connectors (Slack, Gmail, Calendar, Drive, ...) reach this role's chats:
    `roles.<role>.connectors`, default on. Sending through them stays behind approvals.messages (guard)."""
    return cfg.get("roles", {}).get(role, {}).get("connectors", True) is not False


def capable_roles(cfg: dict) -> set[str]:
    """The top chat (the assistant, or the lead when it is on top) and the lead: fully capable by default: all tools, connectors, slash commands."""
    from agentrykit import roles as R
    return {R.top_role(cfg), "lead"}


def slash_commands_on(cfg: dict, role: str) -> bool:
    """Slash commands and the skills list: on unless `launch.slash_commands` or `roles.<role>.slash_commands`
    is false; a role that lists `skills` keeps them whatever those say."""
    r = cfg.get("roles", {}).get(role, {})
    if r.get("skills"):
        return True
    return cfg.get("launch", {}).get("slash_commands", True) is not False and r.get("slash_commands", True) is not False


def role_tools(cfg: dict, role: str) -> str:
    """Built-in tools for the role's chats; "" = Claude's full set (no --tools flag). The top chat and the
    lead get the full set unless their own role names tools (launch.tools is for the team)."""
    own = cfg.get("roles", {}).get(role, {}).get("tools")
    if not own and role in capable_roles(cfg):
        return ""
    v = own or cfg.get("launch", {}).get("tools") or DEFAULT_TOOLS
    if isinstance(v, (list, tuple)):
        v = ",".join(str(x) for x in v)
    v = str(v).replace(" ", "")
    return "" if v.lower() in ("all", "default") else v


def ticket_tools(state: Path, cfg: dict, role: str, ticket: str) -> str:
    """The role's tools plus the ones granted to this ticket (`ak tools grant`)."""
    from agentrykit.toolgrant import effective_tools
    try:
        t = B.Board(state).get(ticket)
    except Exception:  # no board or no such ticket: the role's list
        t = None
    return effective_tools(cfg, role, t)


def claude_config_file(env: dict[str, str]) -> Path:
    """Claude Code's global config for the login the chat runs on."""
    d = env.get("CLAUDE_CONFIG_DIR")
    return Path(d).expanduser() / ".claude.json" if d else Path(env.get("HOME") or Path.home()) / ".claude.json"


def _edit_claude_json(f: Path, edit, tries: int = 3) -> bool | None:
    """Read-modify-write Claude's global config. `edit(data)` changes it in place and returns True to
    write, False for "nothing to do". Retried if Claude rewrote the file meanwhile; None = left alone."""
    for _ in range(tries):
        try:
            st = f.stat()
            raw = f.read_text()
            data = json.loads(raw) if raw.strip() else {}
        except FileNotFoundError:
            st, data = None, {}
        except (OSError, json.JSONDecodeError):
            return None  # unreadable or mid-write by Claude: leave it alone
        if not isinstance(data, dict):
            return None
        if not edit(data):
            return False
        try:
            if st is not None and f.stat().st_mtime_ns != st.st_mtime_ns:
                continue  # Claude rewrote it while we read: start over
            f.parent.mkdir(parents=True, exist_ok=True)
            tmp = f.with_name(f".{f.name}.ak-{os.getpid()}")
            tmp.write_text(json.dumps(data, indent=2) + "\n")
            os.chmod(tmp, (st.st_mode & 0o777) if st is not None else 0o600)
            os.replace(tmp, f)
            return True
        except OSError:
            return None
    return None


def pretrust(path: Path, env: dict[str, str], tries: int = 3, record: Path | None = None) -> bool:
    """Record `path` as trusted for the chat's login, as accepting Claude's trust dialog would.
    Returns True when it is (already or now) trusted. When we add the entry and `record` is given,
    the (file, path) pair is appended there so `ak uninstall --purge` can take it back out.
    An inherited CLAUDE_CONFIG_DIR outside HOME is left alone (a sandbox HOME must not write into the
    real login); only HOME's own config or a login the kit chose (AGENTRYKIT_ACCOUNT) is written."""
    key = os.path.realpath(path)
    f = claude_config_file(env)
    d = env.get("CLAUDE_CONFIG_DIR")
    if d and d != env.get("AGENTRYKIT_ACCOUNT"):
        home = os.path.realpath(env.get("HOME") or Path.home())
        if not os.path.realpath(Path(d).expanduser()).startswith(home.rstrip(os.sep) + os.sep):
            return False

    # ~/.claude as the chosen login: Claude Code then reads ~/.claude/.claude.json, which never
    # went through first run (that state lives in ~/.claude.json), so the chat would sit on a welcome screen.
    home_dir = Path(env.get("HOME") or Path.home())
    first_run = {}
    if d and os.path.realpath(Path(d).expanduser()) == os.path.realpath(home_dir / ".claude"):
        try:
            main = json.loads((home_dir / ".claude.json").read_text())
            first_run = {k: main[k] for k in ("hasCompletedOnboarding", "lastOnboardingVersion") if k in main}
        except (OSError, ValueError, TypeError):
            pass

    def edit(data: dict) -> bool:
        changed = False
        for k, v in first_run.items():
            if k not in data:
                data[k] = v
                changed = True
        projects = data.setdefault("projects", {})
        if projects.get(key, {}).get("hasTrustDialogAccepted") is True:
            return changed
        projects.setdefault(key, {})["hasTrustDialogAccepted"] = True
        return True

    r = _edit_claude_json(f, edit, tries)
    if r and record is not None:
        try:
            done = json.loads(record.read_text()) if record.is_file() else []
        except (OSError, json.JSONDecodeError):
            done = []
        if [str(f), key] not in done:
            done.append([str(f), key])
            record.parent.mkdir(parents=True, exist_ok=True)
            record.write_text(json.dumps(done) + "\n")
    return r is not None


def untrust(config_file: Path, path: str) -> bool:
    """Undo pretrust: drop the trust flag for `path` (and the entry if nothing else is in it)."""
    def edit(data: dict) -> bool:
        entry = (data.get("projects") or {}).get(path)
        if not isinstance(entry, dict) or "hasTrustDialogAccepted" not in entry:
            return False
        del entry["hasTrustDialogAccepted"]
        if not entry:
            del data["projects"][path]
        return True
    return bool(_edit_claude_json(Path(config_file), edit))


def worktree_main(path: Path) -> Path | None:
    """The main checkout when path is the top of a linked git worktree (its .git is a file naming a gitdir that has
    a commondir), else None. Files only, no git call; a submodule's .git file has no commondir and is not one."""
    try:
        line = (path / ".git").read_text().strip() if (path / ".git").is_file() else ""
        if not line.startswith("gitdir:"):
            return None
        gitdir = (path / line[len("gitdir:"):].strip()).resolve()
        common = (gitdir / (gitdir / "commondir").read_text().strip()).resolve()
    except OSError:
        return None
    return common.parent if common.name == ".git" else common


def shim_kit(kit: Path | None = None) -> Path:
    """The kit code a shared shim runs: the running kit, but never a linked worktree. A developer of the kit's
    own repo runs ak from agentrykit-wt/T-n; a shim written from there would make every chat of every project run
    that unmerged branch. Then the main checkout is used. A worker tests its branch only through its own PYTHONPATH."""
    kit = kit or Path(__file__).resolve().parent.parent
    main = worktree_main(kit)
    return main if main and (main / "agentrykit" / "__main__.py").is_file() else kit


def shim_pythonpath(shim: Path) -> Path | None:
    """The kit folder a written <state>/bin/ak runs (its PYTHONPATH), or None when it is not one of ours."""
    try:
        m = re.search(r"^PYTHONPATH=(\S+?)\$\{PYTHONPATH", shim.read_text(), re.M)
    except OSError:
        return None
    if not m:
        return None
    try:
        return Path(shlex.split(m.group(1))[0])
    except (ValueError, IndexError):
        return None


def ensure_shim(state: Path, kit: Path | None = None) -> Path:
    """<state>/bin/ak: runs this kit with this python, whatever PATH and PYTHONPATH the chat has. Never a linked
    worktree's code (shim_kit). <state>/bin/ardia: the real ardia, its 'too many programs' refusal retried."""
    d = state / "bin"
    d.mkdir(parents=True, exist_ok=True)
    kit = str(shim_kit(kit))
    text = ("#!/bin/sh\n# written by agentrykit launch\n"
            f"PYTHONPATH={shlex.quote(kit)}${{PYTHONPATH:+:$PYTHONPATH}} exec {shlex.quote(sys.executable)} "
            "-P -m agentrykit \"$@\"\n")
    ardia = ("#!/bin/sh\n# written by agentrykit launch (retries Ardia's 'too many programs' refusal)\n"
             f"AK_ARDIA_SHIM={shlex.quote(str(d))} PYTHONPATH={shlex.quote(kit)}${{PYTHONPATH:+:$PYTHONPATH}} "
             f"exec {shlex.quote(sys.executable)} -P -m agentrykit.ardia_shim \"$@\"\n")
    from agentrykit import roles
    on = bool(roles.machine_context()["ardia"])        # an add-on: no `ardia` on PATH where it is off
    if not on:
        (d / "ardia").unlink(missing_ok=True)
    for p, body in ((d / "ak", text), (d / "ardia", ardia))[:2 if on else 1]:
        if not p.is_file() or p.read_text() != body:
            p.write_text(body)
        p.chmod(0o755)
    return d


def with_shim(path: str, shim: Path) -> str:
    parts = [x for x in (path or "").split(os.pathsep) if x and x != str(shim)]
    return os.pathsep.join([str(shim), *parts])


def chat_account(cfg: dict, account: str = "", env: dict[str, str] | None = None) -> str:
    """The Claude config dir a chat runs on (agentrykit.account.resolve); LaunchError when there is none."""
    from agentrykit import account as A
    try:
        return A.resolve(cfg, account, env)
    except A.NoAccount as e:
        raise LaunchError(str(e)) from None


ARDIA_IDLE_MS = "180000"   # an Ardia session's daemon ends 3 min after its last use, not the default 1 h


def browser_session(*parts: str) -> str:
    """The chat's own Ardia session (AGENT_BROWSER_SESSION), so `ardia browse close` closes only its tabs:
    stable, one per chat, [A-Za-z0-9_.-] only."""
    return re.sub(r"[^A-Za-z0-9_.-]", "-", "-".join(p for p in parts if p))


def clean_env(base: dict[str, str], account: str, extra: dict[str, str], shim: Path | None = None) -> dict[str, str]:
    """Inherited env minus Claude session vars. CLAUDE_CONFIG_DIR: `account` when given, else the caller's
    (the chat builders always choose one: chat_account)."""
    env = {k: v for k, v in base.items() if not CLEAN_ENV.match(k)}
    if account:
        env["CLAUDE_CONFIG_DIR"] = str(Path(account).expanduser())
        env["AGENTRYKIT_ACCOUNT"] = env["CLAUDE_CONFIG_DIR"]
    if shim:
        env["PATH"] = with_shim(env.get("PATH", ""), shim)
    env.update(extra)
    return env


AUTOCOMPACT_MIN_K, AUTOCOMPACT_MAX_K = 100, 400      # Claude Code takes no less than 100k


def autocompact(value: object, default_k: int = 150) -> str:
    """The --autocompact of a chat: every chat gets one, and none above 400k. Without it a model with a 1M window
    fills up to that, and every turn re-reads all of it."""
    m = re.fullmatch(r"(\d+)(k?)", str(value or "").strip().lower())
    k = (int(m[1]) if m[2] else int(m[1]) // 1000) if m else default_k
    return f"{min(AUTOCOMPACT_MAX_K, max(AUTOCOMPACT_MIN_K, k))}k"


def _title(state: Path, ticket: str) -> str:
    """The ticket's title; one that can't be read counts as a review ticket (its diffs stay whole)."""
    try:
        return str(B.Board(state).get(ticket)["title"])
    except Exception:  # noqa: BLE001
        return "review"


def build_command(root: Path, cfg: dict, state: Path, role: str, *, ticket: str = "", account: str = "",
                  model: str = "", effort: str = "", name: str = "", message: str = "",
                  base_env: dict[str, str] | None = None, cwd: Path | None = None,
                  chat: bool = False) -> tuple[list[str], dict[str, str]]:
    """`chat`: add the role's (or ticket's) own session id, resuming that chat when it exists
    (agentrykit.share); off for probes and one-shot runs."""
    if role not in cfg.get("roles", {}):
        raise LaunchError(f"role {role!r} is not in the config")
    r = cfg["roles"][role]
    model = model or r.get("model") or "opus"
    effort = effort or r.get("effort") or "medium"
    proj = cfg.get("project", {}).get("name") or root.name
    name = name or (f"{proj} {role.capitalize()} · {ticket}" if ticket else f"{proj} {role.capitalize()}")
    base = dict(os.environ if base_env is None else base_env)
    from agentrykit import logins
    if chat and not account and not ticket:
        account = logins.get().resume_dir(cfg, state, role, cwd or root, base)
    account = chat_account(cfg, account, base)
    agent = write_agent(root, cfg, role, model, effort, cwd=cwd)
    flags = permission_flags(root, cfg)
    from agentrykit import guard
    full = guard.mode47_on(root, base)    # 47 mode: all tools, own settings, connectors, no sandbox
    if full and "--dangerously-skip-permissions" not in flags:
        flags = ["--dangerously-skip-permissions"]      # and no permission prompts
    box = None if full else sandbox_settings(cfg, state, cwd or root, root, account, role)
    if box:
        flags = with_settings(flags, box)
    argv = ["claude", *flags, "--agent", agent, "--model", model, "--effort", effort, "-n", name]
    lc = cfg.get("launch", {})
    # `=` form: --mcp-config and --tools are variadic and would swallow the first message after them.
    # The role's own servers always come in. --strict-mcp-config drops the login's claude.ai connectors, so
    # only a role with connectors = false gets it; and an EMPTY --mcp-config drops them too (Claude Code
    # 2.1.325, measured), so a role with no servers of its own gets no --mcp-config at all.
    mcp = write_mcp(root, cfg, state, role)
    strict = lc.get("strict_mcp", True) and not connectors_on(cfg, role) and not full
    if strict:
        argv.append("--strict-mcp-config")
    if strict or role_mcp_names(cfg, role):
        argv.append(f"--mcp-config={mcp}")
    tools = "" if full else role_tools(cfg, role)
    if tools and ticket:
        tools = ticket_tools(state, cfg, role, ticket)
    if tools:
        argv.append(f"--tools={tools}")
    sources = str(lc.get("setting_sources") or "")
    # Workers always get it. A project whose sources leave out "project" (its .claude/settings.json is not for the
    # dev chats, e.g. a bot's runtime file that denies Bash) gets it for every chat, top and 47 mode too.
    no_project = bool(sources) and "project" not in {x.strip() for x in sources.split(",")}
    if sources and ((r.get("kind", "team") == "team" and not full) or no_project):
        argv += ["--setting-sources", sources]
        approvals = mcp_approval_settings(account, str(lc["setting_sources"]), cwd or root)
        if approvals:
            argv = with_settings(argv, approvals)
    argv += ["--autocompact", autocompact(r.get("autocompact"))]
    if not slash_commands_on(cfg, role):
        argv.append("--disable-slash-commands")
    # Remote Control: only the project's top chat shows on the phone, titled with its project;
    # every other kit chat starts with it off, whatever the login's own remoteControlAtStartup says.
    from agentrykit import roles as R
    top = role == R.top_role(cfg) and not ticket
    argv = with_settings(argv, {"remoteControlAtStartup": top})
    off = lc.get("worker_plugins_off") or []
    if off and r.get("kind", "team") == "team":     # only in this chat; the login's own settings stay
        argv = with_settings(argv, {"enabledPlugins": {str(p): False for p in off}})
    if top:
        argv.append(f"--remote-control={name if proj.lower() in name.lower() else f'{proj} · {name}'}")
    if not message:
        message = (f"You are {name}, started for ticket {ticket}. Run `ak board show {ticket}` and follow your "
                   "role's ticket steps.") if ticket else f"You are {name}. Follow your role's start steps."
    extra = {"AGENTRYKIT_NAME": name, "AGENTRYKIT_ROLE": role, "AGENTRYKIT_ROOT": str(root),
             "AGENTRYKIT_STATE_DIR": str(state)}
    if ticket:
        extra["AGENTRYKIT_TICKET"] = ticket
    limit = int(lc.get("output_limit", 10000) or 0)
    if ticket and limit > 0 and "--settings" in argv:          # worker chats only
        from agentrykit import cutout
        hooks = json.loads(argv[argv.index("--settings") + 1]).get("hooks")
        if hooks:
            argv = with_settings(argv, {"hooks": {**hooks, "PostToolUse": [guard.cutout_entry()]}})
            extra["AGENTRYKIT_OUTPUT_LIMIT"] = str(limit)
            extra["AGENTRYKIT_FULL_DIFFS"] = "1" if cutout.full_diffs(role, _title(state, ticket)) else ""
    extra["AGENT_BROWSER_SESSION"] = browser_session("ak", state.name, role, ticket)   # own Ardia tabs
    env = clean_env(base, account, extra, ensure_shim(state))
    env.setdefault("AGENT_BROWSER_IDLE_TIMEOUT_MS", ARDIA_IDLE_MS)
    if chat:
        from agentrykit import share
        try:
            moved: list[str] = []
            argv += share.session_args(state, cfg, role, ticket, cwd or root, env, moved)
        except share.ShareError as e:
            raise LaunchError(str(e)) from None
        if moved:                      # a fresh chat, pointed at the one before it
            message += (f"\n\n(Your earlier chat {moved[1] if len(moved) > 1 else logins.get().why_fresh}, so this is a fresh chat. "
                        f"Its transcript is {moved[0]}: read its last lines if you need where it stopped.)")
    argv.append(message)
    return argv, env


def build_home_command(home: Path, name: str, agent: str, *, model: str = "opus", effort: str = "medium",
                       base_env: dict[str, str] | None = None, chat: bool = False,
                       message: str = "") -> tuple[list[str], dict[str, str]]:
    """The machine-wide main chat: no project and no repo; cwd and state are `home`.
    Its agent file, guard hook (rule set `home`, chosen by AGENTRYKIT_ROLE=main) and empty MCP config live
    there; tools are Bash and Read only. `chat`: its own session id, kept in _home/chats/main, like a
    project's top chat (agentrykit.share)."""
    from agentrykit import guard
    home.mkdir(parents=True, exist_ok=True)
    d = home / ".claude" / "agents"
    d.mkdir(parents=True, exist_ok=True)
    f = d / "agentrykit-main.md"
    if not f.is_file() or f.read_text() != agent:
        f.write_text(agent)
    guard.install(home)
    mcp = home / "mcp.json"
    mcp.write_text('{"mcpServers": {}}\n')
    argv = ["claude", "--dangerously-skip-permissions", "--settings", guard.launch_settings(),
            "--agent", "agentrykit-main", "--model", model, "--effort", effort, "-n", name]
    if not guard.mode47_on(None, os.environ if base_env is None else base_env):  # 47 mode: all tools, own settings
        argv += ["--strict-mcp-config", f"--mcp-config={mcp}", "--tools=Bash,Read", "--setting-sources", "project"]
    from agentrykit import registry
    argv += ["--autocompact", autocompact(f"{registry.home_value('autocompact_k')}k", AUTOCOMPACT_MAX_K)]
    argv = with_settings(argv, {"remoteControlAtStartup": True})
    argv.append(f"--remote-control={name}")        # it shows on the phone with the projects' top chats
    # slash commands stay on here too, like every kit chat
    from agentrykit.home import owner_name
    owner = owner_name()
    message = message or f"You are {name}, {owner}'s Personal Assistant over every project. Read overview.json, then follow your start steps."
    extra = {"AGENTRYKIT_NAME": name, "AGENTRYKIT_ROLE": "main", "AGENTRYKIT_HOME": str(home),
             "AGENTRYKIT_STATE_DIR": str(home), "AGENT_BROWSER_SESSION": browser_session("ak", "home", "main")}
    base = dict(os.environ if base_env is None else base_env)
    base.pop("AGENTRYKIT_ROOT", None)
    from agentrykit import logins
    from agentrykit import profile as P
    prof = P.load()
    # no project: the login of the profile
    account = chat_account(prof, logins.get().resume_dir(prof, home, "main", home, base) if chat else "", base)
    env = clean_env(base, account, extra, ensure_shim(home))
    env.setdefault("AGENT_BROWSER_IDLE_TIMEOUT_MS", ARDIA_IDLE_MS)
    if chat:
        from agentrykit import share
        try:
            argv += share.session_args(home, prof, "main", "", home, env)
        except share.ShareError as e:
            raise LaunchError(str(e)) from None
    argv.append(message)
    return argv, env


def _kit_pythonpath() -> str:
    kit = str(Path(__file__).resolve().parent.parent)
    cur = os.environ.get("PYTHONPATH", "").split(os.pathsep)
    return os.pathsep.join([kit] + [x for x in cur if x and x != kit])     # once: each start would add it again


def mode47_env() -> dict[str, str]:
    """`ak --47`: its run token goes to every pane this run starts (tmux gives panes the server's env)."""
    tok = os.environ.get("AGENTRYKIT_47", "")
    return {"AGENTRYKIT_47": tok} if tok else {}


def window_env(root: Path, state: Path, account: str = "") -> list[str]:
    """`-e` args for a tmux window: tmux gives new windows the SERVER's env, so pass what the chat needs."""
    env = {"PYTHONPATH": _kit_pythonpath(), "AGENTRYKIT_ROOT": str(root), "AGENTRYKIT_STATE_DIR": str(state),
           "PATH": with_shim(os.environ.get("PATH", ""), ensure_shim(state))}
    acct = account or os.environ.get("CLAUDE_CONFIG_DIR", "")
    if acct:
        env["CLAUDE_CONFIG_DIR"] = str(Path(acct).expanduser())
    env.update(mode47_env())
    env.update(utf8_env())
    out = []
    for k, v in env.items():
        out += ["-e", f"{k}={v}"]
    return out


def ensure_session(root: Path, cfg: dict) -> None:
    if not has_session(cfg):
        tmux("new-session", "-d", "-s", session_name(cfg), "-n", "board", "-c", str(root),
             *window_env(root, B.kit_state_dir(root)),
             sys.executable, "-m", "agentrykit", "board", "list", "--watch", "5")
        own_session(session_name(cfg), project_label(cfg))


AGENT_ENTRY = ["sudo", "-n", "-u", "ak-agent", "/opt/agentrykit/libexec/ak-agent-entry"]
DISPLAY_ENV = ("AGENTRYKIT_NAME", "AGENTRYKIT_ROLE", "AGENTRYKIT_TICKET", "AGENTRYKIT_ONESHOT")


def strict_tier() -> bool:
    from agentrykit import strict
    return strict.tier() == strict.STRICT


def shared_with_agents(d: str) -> bool:
    """Does the agents' group have write on this Claude config dir (shared by `ak strict setup`)?"""
    import grp
    try:
        grp.getgrnam("ak-agents")
    except KeyError:
        return False
    if not Path(d).is_dir():
        return False
    from agentrykit import logins
    acl = logins.get().strict_acl(d)
    if acl is not None:
        return any(ln.startswith(("group:ak-agents:", "user:ak-agent:")) and "w" in ln.split(":")[2] for ln in acl)
    if not shutil.which("getfacl"):
        return False
    r = subprocess.run(["getfacl", "-cp", d], capture_output=True, text=True)
    return any(ln.startswith(("group:ak-agents:", "user:ak-agent:")) and "w" in ln.split(":")[2][:3]
               for ln in r.stdout.splitlines() if ln.count(":") >= 2)


def owner_pane_refusal(config_dir: str) -> str:
    """Every agent chat can read and write a shared config dir's files, so the owner never runs a Claude
    session of their own on one. "" when this dir is fine for the owner."""
    if config_dir and shared_with_agents(config_dir):
        return (f"{config_dir} is shared with the agents (ak strict setup): the owner does not run a chat on it. "
                "Start chats from the cockpit in the strict tier, or use a Claude config dir of your own.")
    return ""


def _config_dir(account: str, env: dict[str, str] | None = None) -> str:
    env = os.environ if env is None else env
    return str(Path(account).expanduser()) if account else (env.get("CLAUDE_CONFIG_DIR") or
                                                           str(Path.home() / ".claude"))


def _inline_mcp(argv: list[str]) -> list[str]:
    """The agent cannot read the owner's state dir: pass the MCP config itself, not its path."""
    out = []
    for a in argv:
        if a.startswith("--mcp-config="):
            a = "--mcp-config=" + json.dumps(json.loads(Path(a.split("=", 1)[1]).read_text()),
                                              separators=(",", ":"))
        out.append(a)
    return out


def agent_launch(root: Path, cfg: dict, role: str, ticket: str, argv: list[str], env: dict[str, str],
                 cwd: Path) -> str:
    """Strict tier: akd records the launch (the claude command line, its cwd, its Claude config dir); returns its id."""
    from agentrykit import akd
    req = {"op": "launch.create", "role": role, "ticket": ticket, "project": cfg.get("project", {}).get("name") or
           root.name, "worktree": str(cwd), "argv": _inline_mcp(argv), "cwd": str(cwd),
           "config_dir": env.get("CLAUDE_CONFIG_DIR") or chat_account(cfg),
           "env": {k: env[k] for k in DISPLAY_ENV if k in env}}
    try:
        r = akd.request(req)
    except (akd.AkdDown, OSError) as e:
        raise LaunchError(f"akd: {e} (ak akd start)") from None
    if not r.get("ok"):
        raise LaunchError(f"akd refused the launch: {r.get('why')}")
    return r["launch"]["id"]


def attach_launch(lid: str, pid: int) -> None:
    """The process `pid` (a cockpit pane, or `ak do` itself) is the one an entry under it belongs to."""
    from agentrykit import akd
    try:
        ok = akd.request({"op": "launch.attach", "id": lid, "pane_pid": pid}).get("ok")
    except (akd.AkdDown, OSError):
        ok = False
    if not ok:
        raise LaunchError("akd did not take the launch's process")


def _start_as_agent(root: Path, cfg: dict, state: Path, role: str, *, ticket: str, account: str, model: str,
                    effort: str, name: str, packet: Path | None, cwd: Path) -> str:
    """Strict tier: akd holds the launch; the pane runs only `sudo -n -u ak-agent <entry>`, and the
    entry finds its launch by running under this pane."""
    from agentrykit import akd
    argv, env = build_command(root, cfg, state, role, ticket=ticket, account=account, model=model, effort=effort,
                              name=name, message=packet.read_text() if packet else "", cwd=cwd, chat=True)
    lid = agent_launch(root, cfg, role, ticket, argv, env, cwd)
    ensure_session(root, cfg)
    pane = _place(cfg, role, cwd, list(AGENT_ENTRY))
    pid = tmux("display-message", "-p", "-t", pane, "#{pane_pid}", check=False).strip()
    try:
        ok = pid.isdigit() and akd.request({"op": "launch.attach", "id": lid, "pane_pid": int(pid)}).get("ok")
    except (akd.AkdDown, OSError):
        ok = False
    if not ok:
        tmux("kill-pane", "-t", pane, check=False)
        raise LaunchError("akd did not take the pane; closed it")
    from agentrykit import logins
    logins.get().chat_starting(pane, root, role, ticket)
    for opt, v in ((OPT_TICKET, ticket), (OPT_ROLE, role), (OPT_ACCOUNT, account), (OPT_NAME, name)):
        if v:
            tmux("set-option", "-p", "-t", pane, opt, v, check=False)
    if ticket:
        watch_pane_end(pane, state)
    return pane


def _place(cfg: dict, role: str, cwd: Path, args: list[str]) -> str:
    """A new chat goes into its role's tab (the top chat into home), beside the role's other chats."""
    from agentrykit import cockpitbar as CB
    from agentrykit import roles as R
    tab = CB.HOME_TAB if role == R.top_role(cfg) else role
    return CB.place_pane(session_name(cfg), tab, str(cwd), args)


def start_in_cockpit(root: Path, cfg: dict, role: str, *, ticket: str = "", account: str = "", model: str = "",
                     effort: str = "", name: str = "", packet: Path | None = None, cwd: Path | None = None) -> str:
    """Open a window running `ak launch ... --here`; returns its pane id. The window closes when claude exits.
    In the strict tier the window runs the chat as ak-agent instead (_start_as_agent)."""
    state = B.kit_state_dir(root)
    cwd = cwd or root
    if not account and not ticket and role in cfg.get("roles", {}):   # a chat that exists goes on with the login it has
        from agentrykit import logins
        account = logins.get().resume_dir(cfg, state, role, cwd, dict(os.environ))
    account = chat_account(cfg, account)   # before any pane: a refusal reaches the caller
    if strict_tier():
        return _start_as_agent(root, cfg, state, role, ticket=ticket, account=account, model=model, effort=effort,
                               name=name, packet=packet, cwd=cwd)
    refused = owner_pane_refusal(_config_dir(account))
    if refused:
        raise LaunchError(refused)
    from agentrykit import roles as R
    if role == R.top_role(cfg) and not ticket and cwd == root:
        # the top chat lives left of the board in the home tab, never in a window of its own
        build_command(root, cfg, state, role, account=account, model=model, effort=effort, name=name, chat=True)
        from agentrykit import cockpit as CK
        pane = CK.place_top(root, cfg, account=account, message_file=str(packet) if packet else "")
        if not pane:
            raise LaunchError("the home tab has no room for the top chat; run `ak cockpit up`")
        return pane
    # build once here so config errors surface to the caller, not inside a window that closes at once
    build_command(root, cfg, state, role, ticket=ticket, account=account, model=model, effort=effort, name=name,
                  cwd=cwd, chat=True)
    ensure_session(root, cfg)
    cmd = [sys.executable, "-m", "agentrykit", "launch", role, "--here"]
    for flag, v in (("--ticket", ticket), ("--account", account), ("--model", model), ("--effort", effort),
                    ("--name", name), ("--message-file", str(packet) if packet else ""),
                    ("--cwd", str(cwd) if cwd != root else "")):
        if v:
            cmd += [flag, v]
    pane = _place(cfg, role, cwd, [*window_env(root, state, account), *cmd])  # argv form: no shell, so pane_pid = claude after exec
    for opt, v in ((OPT_TICKET, ticket), (OPT_ROLE, role), (OPT_ACCOUNT, account), (OPT_NAME, name)):
        if v:
            tmux("set-option", "-p", "-t", pane, opt, v, check=False)
    pid = tmux("display-message", "-p", "-t", pane, "#{pane_pid}", check=False).strip()
    if pid:
        tmux("set-option", "-p", "-t", pane, OPT_PID, pid, check=False)
    if ticket:
        watch_pane_end(pane, state)
    return pane


# ---------------------------------------------------------------- how a worker pane ended
PANE_LOG = "panes.log"


def note_pane_end(state: Path, kind: str, **fields) -> None:
    """One line in <state>/logs/panes.log: which worker chat ended, how, and on whose word. Dispatch quotes the
    last one in its "its chat is gone" note. Never raises: a log must not stop what it records."""
    # the claim's clock: a bare strftime() reads a coarser one, up to some ms behind, so a retire could seem older than its claim
    ev = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(time.time())), "kind": kind,
          **{k: v for k, v in fields.items() if v not in ("", None, [])}}
    try:
        (state / "logs").mkdir(parents=True, exist_ok=True)
        with (state / "logs" / PANE_LOG).open("a") as fh:
            fh.write(json.dumps(ev, sort_keys=True) + "\n")
    except OSError:
        pass


def watch_pane_end(pane: str, state: Path) -> None:
    """When the chat in this worker pane exits, tmux keeps the dead pane just long enough for its pane-died hook
    to record the exit status, signal and last screen lines (`ak pane-died`), then closes it. Without this a
    pane vanishes without a trace, and a chat that died three times cannot be told from one that was killed."""
    rec = (f"PYTHONPATH={shlex.quote(_kit_pythonpath())} {shlex.quote(sys.executable)} -m agentrykit pane-died "
           f"--state={shlex.quote(str(state))} --pane=#{{hook_pane}} --status=#{{pane_dead_status}} "
           f"--signal=#{{pane_dead_signal}}")
    # the close runs inside run-shell, after the record whatever it returns: on tmux 3.4 a `; kill-pane` after
    # run-shell in the hook's own command list leaves the dead pane open
    rec = f"{rec} ; tmux kill-pane -t #{{hook_pane}}".replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$")
    tmux("set-option", "-p", "-t", pane, "remain-on-exit", "on", check=False)
    tmux("set-hook", "-p", "-t", pane, "pane-died", f'run-shell "{rec}"', check=False)


def last_pane_end(state: Path, pane: str, ticket: str) -> str:
    """How the chat of `ticket` in `pane` ended, in a few words, from panes.log; "" when nothing was logged."""
    try:
        lines = (state / "logs" / PANE_LOG).read_text().splitlines()[-200:]
    except OSError:
        return ""
    for line in reversed(lines):
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("kind") != "pane_died" or ev.get("pane") != pane or ev.get("ticket") != ticket:
            continue
        how = f"signal {ev['signal']}" if ev.get("signal") else f"exit status {ev.get('status', '?')}"
        return f"its claude ended with {how} at {ev['ts'][11:19]}"
    return ""


def retired_by_self(state: Path, tickets: list[dict]) -> set[str]:
    """in-progress tickets whose chat ran `ak retire` itself since its current claim. Its claude then
    exits on our SIGTERM (143): that is a clean end, never a dead chat to count against the ticket."""
    try:
        lines = (state / "logs" / PANE_LOG).read_text().splitlines()[-400:]
    except OSError:
        return set()
    stops: dict[str, list[str]] = {}
    for line in lines:
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("kind") == "chat_stopped" and ev.get("own") and ev.get("ticket"):
            stops.setdefault(ev["ticket"], []).append(str(ev.get("ts", "")))
    out = set()
    for t in tickets:
        at = str((t.get("claim") or {}).get("at") or "")
        try:
            claimed = B.parse_time(at)
        except (TypeError, ValueError):
            claimed = None
        for ts in stops.get(t["id"], []):
            try:
                when = _dt.datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S%z")
            except ValueError:
                continue
            if claimed is None or when >= claimed:
                out.add(t["id"])
    return out


def _cmd_pane_died(a) -> int:
    """Run by a worker pane's pane-died hook while the dead pane still exists: record what it was and how it
    ended. A stop the kit asks for (`ak retire --finish`) logs a chat_stopped line just before, so the two lines
    together say who and why; a death with no such line was the chat itself or something outside the kit."""
    fmt = SEP.join(["#{" + o + "}" for o in (OPT_TICKET, OPT_ROLE, OPT_ACCOUNT, OPT_NAME, OPT_PID)])
    try:
        info = tmux("display-message", "-p", "-t", a.pane, fmt, check=False).rstrip("\n").split(SEP)
        screen = tmux("capture-pane", "-p", "-t", a.pane, "-S", "-40", check=False).splitlines()
    except LaunchError:
        info, screen = [], []
    ticket, role, account, name, pid = (info + [""] * 5)[:5]
    sig = getattr(signal, f"SIG{a.signal.upper().removeprefix('SIG')}", None) if a.signal else None
    if sig:                                 # tmux on macOS gives the name ("term"), on Linux the number
        a.signal = str(int(sig))
    note_pane_end(Path(a.state), "pane_died", pane=a.pane, ticket=ticket, role=role, account=account, name=name,
                  pid=pid, status=a.status, signal=a.signal, tail=[ln.rstrip() for ln in screen if ln.strip()][-12:])
    return 0


# ---------------------------------------------------------------- retire
def _cmdline(pid: int) -> str:
    try:
        return procfs.read(pid, "cmdline").replace(b"\0", b" ").decode(errors="ignore")
    except OSError:
        r = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True)
        return r.stdout.strip()


def _started_for(pid: int, ticket: str) -> bool:
    """Was this process started for this ticket? A pid file can outlive its worker and the pid be reused by
    another claude: its environment names the ticket it was launched for. Where /proc is not readable
    (macOS) the command line is all there is to go on."""
    try:
        env = procfs.read(pid, "environ").split(b"\0")
    except OSError:
        return True
    return f"AGENTRYKIT_TICKET={ticket}".encode() in env


def _pid_ticket(pid: int) -> str:
    """The ticket this process was started for (its environment), else this shell's own."""
    try:
        for kv in procfs.read(pid, "environ").split(b"\0"):
            if kv.startswith(b"AGENTRYKIT_TICKET="):
                return kv.split(b"=", 1)[1].decode(errors="ignore")
    except OSError:
        pass
    return os.environ.get("AGENTRYKIT_TICKET", "")


def retire_target(pane_info: dict) -> int:
    """The pid to stop: the pane's own root process, only if this kit started it and it is claude."""
    if not pane_info.get("ticket"):
        raise LaunchError("only worker chats started for a ticket retire (this pane has no ticket)")
    pid, recorded = pane_info.get("pid", ""), pane_info.get("ak_pid", "")
    if not pid.isdigit() or pid != recorded:
        raise LaunchError("this pane's process was not started by the kit; not stopping it")
    if "claude" not in _cmdline(int(pid)):
        raise LaunchError(f"pid {pid} is not a claude process; not stopping it")
    return int(pid)


def retire_pane(cfg: dict, pane: str, reason: str, grace: float = 120.0) -> int:
    """Retire a worker chat from outside (a plugin's ctx.retire_chat): ask it to checkpoint and run
    `ak retire`, and stop its claude process after `grace` seconds if it has not. Kit-started worker
    panes only (retire_target refuses anything else). Returns the pid that will be stopped."""
    fmt = SEP.join(["#{pane_pid}", "#{" + OPT_TICKET + "}", "#{" + OPT_PID + "}"])
    pid, ticket, ak_pid = (tmux("display-message", "-p", "-t", pane, fmt).rstrip("\n").split(SEP) + ["", ""])[:3]
    target = retire_target({"pid": pid, "ticket": ticket, "ak_pid": ak_pid})
    msg = (f"[ak] {reason}. Write a checkpoint on {ticket} now (ak board set {ticket} --checkpoint \"...\"), "
           f"commit what is safe, then run: ak retire")
    from agentrykit import watcher
    watcher.type_message(pane, msg, cfg=cfg)   # quiet pane, then text and a checked Enter
    subprocess.Popen([sys.executable, "-m", "agentrykit", "retire", "--finish", str(target), "--delay", str(grace),
                      "--why", f"retired from outside: {reason}"],
                     start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, env={**os.environ, "PYTHONPATH": _kit_pythonpath(),
                                                     "AGENTRYKIT_STATE_DIR": str(B.kit_state_dir())})
    return target


def _retire_oneshot(delay: float) -> int:
    """`ak retire` from an `ak do` worker: stop the claude that `ak do` started (its pid file), no dispatch."""
    ticket, state = os.environ.get("AGENTRYKIT_TICKET", ""), os.environ.get("AGENTRYKIT_STATE_DIR", "")
    f = Path(state) / "oneshot" / f"{ticket}.pid"
    pid = f.read_text().strip() if ticket and state and f.is_file() else ""
    if not pid.isdigit() or "claude" not in _cmdline(int(pid)) or not _started_for(int(pid), ticket):
        print("ak retire: no `ak do` worker to stop; exit the chat yourself", file=sys.stderr)
        return 2
    subprocess.Popen([sys.executable, "-m", "agentrykit", "retire", "--finish", pid, "--delay", str(delay),
                      "--oneshot"], start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, env={**os.environ, "PYTHONPATH": _kit_pythonpath()})
    print(f"Retiring {ticket}: this chat exits in {delay:g} s and `ak do` shows the diff. Don't run anything else.")
    return 0


def _retire_headless(delay: float) -> int:
    """`ak retire` from a headless worker: stop the claude its run record names, then dispatch."""
    from agentrykit import headless as H
    ticket, state = os.environ.get("AGENTRYKIT_TICKET", ""), os.environ.get("AGENTRYKIT_STATE_DIR", "")
    rec = H.read_record(Path(state), ticket) if ticket and state else None
    pid = str((rec or {}).get("pid", ""))
    if not H.alive(pid) or not _started_for(int(pid), ticket):
        print("ak retire: no headless worker to stop; end your reply and the run closes", file=sys.stderr)
        return 2
    subprocess.Popen([sys.executable, "-m", "agentrykit", "retire", "--finish", pid, "--delay", str(delay)],
                     start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, env={**os.environ, "PYTHONPATH": _kit_pythonpath()})
    print(f"Retiring {ticket}: this run ends in {delay:g} s. Don't run anything else.")
    return 0


RETIRE_OTHERS = ("assistant", "lead")   # chats that may retire another ticket's stuck worker


def _retire_ticket(tid: str, why: str) -> int:
    """`ak retire --ticket T-n`: the top chat, the lead or the owner closes a stuck worker's chat (asked to
    checkpoint first, closed after a short grace); the ticket keeps its state."""
    from agentrykit import owner
    role = owner.chat_role()
    if role and role not in RETIRE_OTHERS:
        print(f"ak retire --ticket: for the top chat, the lead and the owner, not the {role} chat; "
              "a worker retires itself with `ak retire`", file=sys.stderr)
        return 2
    cfg = B.kit_config()
    hits = [w for w in running_workers(cfg) if w.get("ticket") == tid]
    if not hits:
        print(f"ak retire: no running chat for {tid}", file=sys.stderr)
        return 2
    B._stop_chat(tid, why or f"{tid} was retired by {B.me()}")
    return 0


def _cmd_retire(a) -> int:
    if isinstance(getattr(a, "ticket", None), str) and a.ticket:
        return _retire_ticket(a.ticket, a.why)
    if a.finish:
        time.sleep(a.delay)
        pid = int(a.finish)
        if "claude" in _cmdline(pid):
            state = os.environ.get("AGENTRYKIT_STATE_DIR", "")
            if state:
                note_pane_end(Path(state), "chat_stopped", pid=str(pid), by="ak retire",
                              why=a.why or "the chat ran `ak retire`", ticket=_pid_ticket(pid),
                              own="1" if not a.why else "")
            try:
                os.kill(pid, 15)
            except ProcessLookupError:
                pass
        if a.oneshot:
            return 0
        time.sleep(8)
        subprocess.run([sys.executable, "-m", "agentrykit", "dispatch"], capture_output=True)
        return 0
    # `ak do` and headless workers first: started from the person's own tmux, they inherit its TMUX_PANE
    if os.environ.get("AGENTRYKIT_ONESHOT"):
        return _retire_oneshot(a.delay)
    if os.environ.get("AGENTRYKIT_HEADLESS") == "1":
        return _retire_headless(a.delay)
    pane = os.environ.get("TMUX_PANE")
    if not pane:
        print("ak retire: not inside a cockpit pane", file=sys.stderr)
        return 2
    fmt = SEP.join(["#{pane_pid}", "#{" + OPT_TICKET + "}", "#{" + OPT_PID + "}"])
    try:
        pid, ticket, ak_pid = (tmux("display-message", "-p", "-t", pane, fmt).rstrip("\n").split(SEP) + ["", ""])[:3]
        target = retire_target({"pid": pid, "ticket": ticket, "ak_pid": ak_pid})
    except LaunchError as e:
        print(f"ak retire: {e}", file=sys.stderr)
        return 2
    subprocess.Popen([sys.executable, "-m", "agentrykit", "retire", "--finish", str(target), "--delay", str(a.delay)],
                     start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, env={**os.environ, "PYTHONPATH": _kit_pythonpath()})
    print(f"Retiring {ticket}: this chat exits in {a.delay:g} s. Don't run anything else.")
    return 0


# ---------------------------------------------------------------- CLI
def _refused(e: LaunchError, here: bool, inp=None, out=None) -> int:
    """A refused start. In a pane (`--here` on a terminal) the message stays on screen until Enter, so the
    pane does not close before anyone reads why; elsewhere it is one stderr line."""
    print(f"ak launch: {e}", file=sys.stderr)
    inp = inp or sys.stdin
    if here and inp.isatty():
        out = out or sys.stdout
        out.write(f"\n  \x1b[1mThis chat was not started.\x1b[0m\n\n  {e}\n\n  Press Enter to close this pane.\n")
        out.flush()
        try:
            inp.readline()
        except (OSError, KeyboardInterrupt):
            pass
    return 2


def _cmd_launch(a) -> int:
    if a.role == "main":   # the machine-wide main chat: no project
        from agentrykit import home
        try:
            return home.launch_main(Path(a.message_file).read_text().strip() if a.message_file else "")
        except LaunchError as e:
            return _refused(e, a.here)
    root = B.project_root()
    cfg = B.kit_config(root)
    state = B.kit_state_dir(root)
    if not a.account and not a.ticket:   # a role's own chat may have a login of its own
        from agentrykit import logins
        a.account = logins.get().role_login(cfg, a.role)
    try:
        if a.here or a.print:
            msg = Path(a.message_file).read_text() if a.message_file else ""
            argv, env = build_command(root, cfg, state, a.role, ticket=a.ticket or "", account=a.account or "",
                                      model=a.model or "", effort=a.effort or "", name=a.name or "", message=msg,
                                      cwd=Path(a.cwd) if a.cwd else None, chat=True)
            if a.print:
                print(shlex.join(argv[:-1]) + " <first message>")
                return 0
            if not shutil.which("claude"):
                raise LaunchError("claude is not on PATH")
            from agentrykit import strict
            refused = "" if strict.is_agent_user() else owner_pane_refusal(_config_dir("", env))
            if refused:
                raise LaunchError(refused)
            if cfg.get("launch", {}).get("pretrust", True):
                pretrust(root, env, record=state / "pretrusted.json")  # worktrees of the repo inherit the root's trust
            os.chdir(a.cwd or root)
            from agentrykit import logins
            logins.get().chat_starting(os.environ.get("TMUX_PANE", ""), root, a.role, a.ticket or "")
            os.execvpe("claude", argv, env)
        pane = start_in_cockpit(root, cfg, a.role, ticket=a.ticket or "", account=a.account or "",
                                model=a.model or "", effort=a.effort or "", name=a.name or "")
        print(f"started {a.role}{' for ' + a.ticket if a.ticket else ''} in {session_name(cfg)} pane {pane}")
        return 0
    except LaunchError as e:
        return _refused(e, a.here)


def register(sub) -> None:
    p = sub.add_parser("launch", help="start a claude chat for a role (lean flags, per-role MCP)")
    p.add_argument("role")
    p.add_argument("--ticket")
    from agentrykit import logins
    p.add_argument("--account", help=logins.get().account_help)
    p.add_argument("--model")
    p.add_argument("--effort")
    p.add_argument("--name")
    p.add_argument("--message-file", help="first message (dispatch passes the ticket packet)")
    p.add_argument("--cwd", help="directory the chat runs in (a ticket's worktree; default the main checkout)")
    p.add_argument("--here", action="store_true", help="exec claude in this terminal")
    p.add_argument("--print", action="store_true", help="print the command only")
    p.set_defaults(func=_cmd_launch)

    r = sub.add_parser("retire", help="a worker's last command: its chat exits, then dispatch runs")
    r.add_argument("--delay", type=float, default=6)
    r.add_argument("--finish", help=argparse.SUPPRESS)
    r.add_argument("--oneshot", action="store_true", help=argparse.SUPPRESS)
    r.add_argument("--why", default="", help="with --ticket: the reason the worker is shown")
    r.add_argument("--ticket", help="retire that ticket's stuck worker chat (the top chat, the lead or the owner)")
    r.set_defaults(func=_cmd_retire)

    d = sub.add_parser("pane-died", help="(a worker pane's tmux hook) record how its chat ended")
    d.add_argument("--state", required=True)
    d.add_argument("--pane", required=True)
    d.add_argument("--status", default="")
    d.add_argument("--signal", default="")
    d.set_defaults(func=_cmd_pane_died)
