"""The Claude login the chats run on, how much of it is left, and keeping the always-on chats alive.

The rest of the kit asks `get()` and nothing else. The kit's own answer (`OneLogin`): every chat runs on the
Claude config dir named in `claude.config_dir`; how much is left comes from Claude Code's own /usage screen (the
Status tab's readings); an always-on chat that died is started again, and so is Home's main chat. No login file is
ever read.

An add-on may answer instead: a folder on this machine, named by the profile key `kit.addon`, that holds
`agentrykit/logins_addon.py` (class `Logins`, a subclass of OneLogin) and any modules it needs. Those are found
before the kit's own. Empty = the `logins_addon` that came with this copy of the kit, if it has one, else OneLogin.
A folder that is missing, unsafe or does not load is left out: the next answer in that order is used and `ak doctor`
says so. The choice is made once per process; a running watcher and Home ticker restart by themselves on a change.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import importlib
import json
import os
import sys
import time
import tomllib
from pathlib import Path

ADDON = "logins_addon"
KEYS = "logins_keys"              # optional: FIELDS {config key: Field}, HELP, PROFILE (keys a profile may hold), AFTER
READ_OLD_MIN = 60                 # a reading older than this never holds a new chat back
CAP = (3, 3600)                   # at most 3 restarts of one chat an hour


def _x(d: str) -> str:
    return os.path.expanduser(str(d)) if d else ""


# ---------------------------------------------------------------- the kit's own answer

class OneLogin:
    """One login: the config dir in claude.config_dir. The base every add-on extends."""
    name = "one login"
    account_help = argparse.SUPPRESS    # `ak launch --account`: only the kit's own calls pass it
    event = "chats"               # the watcher's event kind for what keep() did
    event_says = "chats restarted"
    where_usage = "the Status tab"
    readings_key = "readings"     # allot.json's name for the rows usage() gives
    when_full = ""                # advice for Home's main chat when the week is spent

    # ---- the login (agentrykit/account.py asks these)
    def configured(self, cfg: dict) -> list[str]:
        """The config dirs the config names."""
        from agentrykit._ccommon import cfg_get
        d = cfg_get(cfg, "claude.config_dir", "")
        return [os.path.normpath(_x(d))] if d else []

    def dirs(self, cfg: dict) -> list[str]:
        """The config dirs agent chats may use."""
        return self.configured(cfg)

    def resolve(self, cfg: dict, account: str, env) -> str:
        """The config dir (expanded) a chat runs on; `account` = the one the caller asks for. Raises NoAccount."""
        from agentrykit import account as A
        mine = self.dirs(cfg)
        if not mine:
            raise A.NoAccount(f"no Claude login is chosen for the agents: AgentryKit never starts a chat on ~/.claude by "
                              f"itself or without CLAUDE_CONFIG_DIR; {A.HOW}")
        if account and A.norm(account) != mine[0]:
            raise A.NoAccount(f"{account} is not the agents' Claude login ({mine[0]}, claude.config_dir)")
        return mine[0]

    def role_login(self, cfg: dict, role: str) -> str:
        """The login this role's own chat runs on; "" = resolve() says."""
        return ""

    def strict_acl(self, d: str) -> list[str] | None:
        """The access rules on this dir, where getfacl does not read them (agentrykit/launch.py); None = use getfacl."""
        return None

    def strict_mac(self):
        """The strict tier on macOS: a module with strict_setup's plan and checks for a Mac; None = Linux only."""
        return None

    # ---- setting up (agentrykit/firstrun.py, detect.py, init_wizard.py)
    answer_names: dict[str, str] = {}     # `ak init` answer files: more short names -> config key

    def may_use(self, prof: dict, d: str) -> bool:
        """May `ak setup` offer this login?"""
        return True

    def store_login(self, prof: dict, d: str) -> None:
        """Write the chosen login into the profile (a dict; the caller saves it)."""
        prof.setdefault("claude", {})["config_dir"] = d

    def setup_rows(self, prof: dict) -> list[tuple[str, bool, str]]:
        """More rows for `ak setup`'s add-on list: (name, on, one line)."""
        return []

    def detect(self, home: Path, prof: dict) -> tuple[dict, list[str]]:
        """What `ak init` can find by itself: ({config key: detect.Found}, notes)."""
        return {}, []

    def fill(self, tree: dict, found: dict, given) -> None:
        """Put what detect() found into a new project's config where nobody answered; given(key) = answered by hand."""

    def ask(self, asker, d, s) -> None:
        """`ak init`'s question; d(key) = the default, s(key, value) stores the answer."""
        s("claude.config_dir", asker.ask("Claude config dir the agents run on (their work uses its plan)",
                                         d("claude.config_dir") or "~/.claude"))

    # ---- a chat's file (agentrykit/share.py)
    def chat_dirs(self, cfg: dict, home: Path, usable: bool = False) -> list[Path]:
        """The config dirs a chat of this project may be in (`usable`: only those agents may use now)."""
        return [Path(d).expanduser() for d in self.configured(cfg)]

    def find_chat(self, state: Path, key: str, sid: str, dirs: list[Path], target: Path, cwd) -> tuple[str, bool, str]:
        """(session id, whether it is there to resume, the older transcript a fresh chat should be told of)."""
        from agentrykit import share
        return share.find_chat(state, key, sid, dirs, target, cwd)

    def resume_dir(self, cfg: dict, state: Path, key: str, cwd, env) -> str:
        """The login a chat that exists has to go on with; "" = resolve() says."""
        return ""

    why_fresh = "could not be resumed"      # "Your earlier chat ..., so this is a fresh chat"

    def link_chat(self, dirs: list[Path], cwd, sid: str, src: Path) -> None:
        """After `ak lead adopt` put a chat (transcript `src`) in place."""

    def link_imported(self, dirs: list[Path], cwd, sid: str, live, dry_run: bool) -> dict:
        """After `ak import chats` took a chat over: more for its row in the report."""
        return {}

    # ---- dispatch
    limits_file = "login.json"    # in the project's state dir: limited until, chats that died at start

    def look(self, root: Path, cfg: dict, now: _dt.datetime):
        """What pick() needs to know once per dispatch pass: the config dirs at their usage ceiling."""
        try:
            return {_x(a["dir"]) for a in self.usage(cfg, now.timestamp())["rows"]
                    if a["known"] and not a["room"] and a["age_min"] <= READ_OLD_MIN}
        except Exception:  # noqa: BLE001 - no readings: nothing holds a chat back
            return set()

    def cannot_run(self, cfg: dict, ticket: dict) -> str:
        """Why this ticket could never run ("" = fine)."""
        return ""

    def pick(self, inp, ticket: dict, role: str, model: str, effort: str, running: list, now: _dt.datetime,
             acts: list, over_cap: bool) -> tuple[str | None, str, str]:
        """(the config dir this ticket's chat starts on | None, why none, the model it runs)."""
        from agentrykit import dispatch as D
        mine = self.dirs(inp.cfg)
        if not mine:
            return None, ("no Claude login is chosen for the agents (claude.config_dir is empty); chats never run on "
                          "~/.claude by themselves"), model
        d = mine[0]
        if d in (inp.login or ()):
            return None, f"the Claude login is at its usage ceiling ({self.where_usage}); new chats wait for a window to reset", model
        held = lambda marks: D._until({os.path.normpath(_x(k)): v for k, v in marks.items()}, d, now)   # noqa: E731 - marked as ~/... too
        until = held(inp.limited)
        if until:
            return None, f"the Claude login is marked limited until {until:%H:%M}", model
        rest = held(inp.resting)
        if rest:
            return None, f"the Claude login is resting after chats that died at start; next try {rest:%H:%M}", model
        return d, "", model

    # ---- plugins
    plugin_hooks: dict[str, str] = {}     # more hooks a plugin may register: name -> what it does (its consent line)
    plugin_context: dict = {}             # more Context methods: name -> fn(ctx)

    def plugin_names(self) -> dict:
        """More names in agentrykit.plugin_api."""
        return {}

    # ---- how much is left
    def read_dirs(self, cfg: dict) -> list[str]:
        """The config dirs whose usage is worth reading."""
        return list(self.dirs(cfg))

    def usage(self, cfg: dict, now: float | None = None) -> dict:
        """{"rows": [the login's 5-hour and weekly %, resets, the reading's age, room]}."""
        from agentrykit import statustab as S
        now = time.time() if now is None else now
        cache = {_x(k): v for k, v in S.read_cache().items() if isinstance(v, dict)}
        return {"rows": [_usage_row(cfg, d, cache.get(_x(d)), now) for d in self.read_dirs(cfg)]}

    def new_chat_row(self, rows: list[dict]) -> dict:
        """The row of `usage` (known ones only, at least one) whose limits new chats go by."""
        return rows[0]

    def unusable(self, cfg: dict) -> set[str]:
        """Config dirs (expanded) no chat can run on now."""
        return set()

    def full_says(self, pct: int, hm: str, read: str) -> tuple[str, str]:
        """(message for the top chat, log line): the 5-hour window is nearly spent."""
        return (f"**The Claude login is at {pct} %+ of its 5 hours** ({hm}, usage watch): {read}. New chats wait for the "
                "window to reset; keep to the work in hand. I'll say once when it has room again.",
                f"the login is at {pct} %+ of its 5 hours: told the top chat")

    def room_says(self, mins: int, hm: str, read: str) -> tuple[str, str]:
        return (f"**The Claude login has room again** after {mins} min ({hm}, usage watch): {read}.",
                "the login is back under the busy line: told the top chat")

    def refresh(self, prof: dict) -> str:
        """After a boot: look at the login again. What to say, "" = nothing."""
        return ""

    def after_boot(self, dry_run: bool = False) -> list[str]:
        """The last step of `ak home boot`, once the chats run again (`dry_run`: what it would do)."""
        return []

    # ---- keeping chats alive
    def keep(self, root: Path, cfg: dict, redispatch: bool = False) -> list[str]:
        """The watcher's duty, every tick: a role's own chat that was running and is gone at two looks in a row is
        started again, same chat, at most CAP times an hour. (The top chat is cockpit.keep_top's; a worker's ticket
        is requeued by dispatch.)"""
        from agentrykit import board as B
        from agentrykit import watcher as W
        did = keep_chats(root, cfg, B.kit_state_dir(root, cfg))
        if did:
            W.log_event(root, self.event, did=did)
            W.deliver(root, cfg, "Chats restarted: " + "; ".join(did))
        return did

    def keep_home(self, now: float, dry: bool = False) -> list[str]:
        """The home ticker's duty: Home's main chat exited while Home is up: start it again, same chat."""
        return keep_home(now, dry)

    def restart_pane(self, root: Path, cfg: dict, state: Path, pane: str, role: str = "") -> str:
        """The cockpit menu's "Restart this chat". What to say."""
        from agentrykit import account as A
        from agentrykit import chatpane as CP
        return CP.restart_pane(root, cfg, state, pane, role, lambda r: A.resolve(cfg))[1]

    def chat_starting(self, pane: str, root: Path | str = "", role: str = "", ticket: str = "") -> None:
        """A chat is about to start in this tmux pane."""

    def watch_chats(self, root: Path, cfg: dict) -> list[str]:
        """The watcher's look at the project's chat panes, every tick. What it did."""
        return []

    def home_chat(self, now: float, dry: bool = False) -> list[str]:
        """The machine ticker's look at the kit's chats, every pass. What it did."""
        return []

    def own_prompt(self, screen: str) -> bool:
        """Is the dialog on this screen one the kit answers itself?"""
        return False

    # ---- the cockpit menu's extra line about a chat's login
    chat_menu = ""                # its label; "" = no line
    chat_menu_failed = "Not done"

    def chat_menu_items(self, client: str, pane: str, root: str, cfg: dict) -> tuple[str, list[str]]:
        return "", []

    def chat_menu_do(self, root: Path, cfg: dict, state: Path, pane: str, choice: str, role: str) -> str:
        return "Nothing to do."

    # ---- the role briefs' lines about usage (agentrykit/roles/*.md: {{pacing}} ...)
    role_text = {
        "pacing": "Usage not spent before its window resets is lost; at 100 % every chat stops. You pace the work:\n"
                  "- Read both windows with their reset times, fresh: `ak usage --read` (5-hour and weekly %). Never act "
                  "on a bare % or a reading over 30 min old.\n"
                  "- Aim for ~80-85 % of each 5-hour window, never 100 %. Dispatch starts no new chat over "
                  "`dispatch.max_5h_pct`.\n"
                  "- A week that ends soon with much left: raise caps (`ak roles set developer cap N`; `ak config set "
                  "limits.max_chats N` is only a ceiling) and queue more tickets.\n"
                  "- A window nearly spent: start nothing new and finish what runs; dispatch goes on by itself after "
                  "the reset.",
        "pacing_home": "- Usage not spent before its window resets is lost. Read both windows with their resets "
                       "(`overview.json`, or `ak usage --read`), never a bare %.\n"
                       "- A project idles while much of the week is left: tell its Assistant to queue more and raise "
                       "caps. Aim for ~80-85 % of each 5-hour window.",
        "home_prompts": "A key pressed after a dialog closes lands in a live chat.",
        "lead_verbs": "ak lead restart",
    }

    # ---- the Status tab (agentrykit/statustab.py)
    refused = ("refused", "Claude Code says this login can't be used now (it answers 403 or asks to sign in)")
    tab_noun = "login"            # "re-read 1 login in 4 s"
    tab_every = ""

    def tab_rows(self, projs) -> list[dict]:
        """What the page shows: [{"dir", ...}]; the other tab_ hooks get these rows back."""
        from agentrykit import statustab as S
        dirs = [d for _n, _r, cfg in projs for d in self.configured(cfg)]
        return [{"dir": d} for d in dict.fromkeys(dirs)] or [{"dir": S.default_account()}]

    def tab_read(self, rows: list[dict]) -> list[str]:
        """The config dirs worth reading."""
        return [r["dir"] for r in rows]

    def tab_recheck(self, projs, rows: list[dict]) -> None:
        """The page's `r`, before it reads usage again."""

    def tab_usage(self, projs, rows: list[dict], cache: dict, refresh, colour: bool, now: float) -> list[str]:
        """The lines under HOW MUCH CLAUDE IS LEFT."""
        from agentrykit import statustab as S
        return [ln for r in rows for ln in ["", *S.usage_lines(S.short_dir(r["dir"]), r["dir"], cache.get(r["dir"]) or {},
                                                               refresh, colour, now, S.stale_min(projs))]]

    def tab_who(self, rows: list[dict], d: str) -> str:
        """Said before a chat's state under WHO IS WORKING: its login."""
        return ""

    def tab_night(self, projs, colour: bool) -> list[str]:
        """More lines after RELEASE."""
        return []

    # ---- pages
    def status_lines(self, now: float) -> tuple[str, str, list[str]]:
        """A block on the Status tab: (heading, note, lines)."""
        return "", "", []

    def doctor_dirs(self, tree: dict) -> list[tuple[str, str, str, str]]:
        """[(level, what, text, how to fix)]: is there a login to run on?"""
        mine = self.configured(tree)
        if not mine:
            return [("fail", "claude login", "none is chosen: no chat can start (the kit never picks one by itself)",
                     "ak setup, or: ak profile set claude.config_dir ~/.claude")]
        if not os.path.isdir(mine[0]):
            return [("fail", "claude login", f"{mine[0]} does not exist",
                     f"CLAUDE_CONFIG_DIR={mine[0]} claude   (sign in once), or change claude.config_dir")]
        return [("ok", "claude login", mine[0], "")]

    def doctor(self, tree: dict) -> list[tuple[str, str, str, str]]:
        """More of the same lines."""
        return []

    def palette(self, section) -> list:
        """Entries for the board pane's `:` list; section(id, title) opens a settings page."""
        return []

    settings_page = ("login", "Claude login", "The login the chats run on, its status and usage limits; pause it")
    settings_keys: tuple = ()     # more config keys (prefixes) on that page
    guide_line = "the chats' Claude login      ak profile set claude.config_dir ~/.claude"   # in `ak settings --guide`
    plugin_table_notes: dict[str, str] = {}     # plugin table -> said behind its help on the plugin's page

    def account_note(self, m, account: str) -> str:
        """On that page (m = settings.Settings): more about this login, after its status."""
        return ""

    def account_hint(self, m, account: str) -> str:
        return ""

    team_page = ""                # more words in Team and schedule's description

    def team_items(self, m) -> list:
        """Rows of its own on Team and schedule (settings.Item)."""
        return []

    def team_palette(self, run) -> list:
        """Entries for the `:` list that open Team and schedule."""
        return []

    def settings_items(self, m) -> list:
        """Rows of its own (settings.Item)."""
        return []

    def account_actions(self, m, account: str) -> list:
        """A login's own page: actions of its own (settings.Item)."""
        return []

    def settings_set(self, m, kind: str):
        """The setter (key, value) -> what to say for an Item of settings_items/account_actions; None = not ours."""
        return None

    # ---- CLI
    def register(self, sub) -> None:
        """`ak lead`: the role chats by hand."""
        p = sub.add_parser("lead", help="a role's own chat: restart it, or make an older chat the role's own")
        s = p.add_subparsers(dest="lcmd", required=True)
        r = s.add_parser("restart", help="restart a role's own chat, same chat")
        r.add_argument("role")
        r.add_argument("--message-file", default="", help="its first message (default: say that it was restarted)")
        from agentrykit import adopt as AD
        AD.add_parser(s)
        p.set_defaults(func=_cmd)


def _usage_row(cfg: dict, d: str, r: dict | None, now: float) -> dict:
    from agentrykit import statustab as S
    from agentrykit import usagewatch as UW
    from agentrykit._ccommon import cfg_get
    out = {"dir": d, "known": False, "room": True, "locked": False, "stale": False, "five": None, "week": None,
           "five_reset_at": None, "week_reset_at": None, "age_min": None, "mode": "", "lead": False}
    num = lambda v: float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None   # noqa: E731
    if not r or "at" not in r or num(r.get("five")) is None and num(r.get("week")) is None:
        return out
    at = float(r["at"])
    fr, wr = (S.reset_at(r[k], at) if r.get(k) else None for k in ("five_reset", "week_reset"))
    five, week = num(r.get("five")) or 0.0, num(r.get("week")) or 0.0
    if fr is not None and fr <= now:                  # the window has reset since the reading
        five, fr = 0.0, None
    if wr is not None and wr <= now:
        week, wr = 0.0, wr + 7 * 86400 * (int((now - wr) // (7 * 86400)) + 1)
    most = cfg_get(cfg, "dispatch.max_5h_pct", 90)
    most = most if isinstance(most, (int, float)) and not isinstance(most, bool) else 90
    age = round((now - at) / 60)
    out.update(known=True, five=five, week=week, five_reset_at=fr, week_reset_at=wr, age_min=age,
               stale=age > UW.stale_min(cfg), room=five < most and week < 98)
    return out


def recent(hist: list, now: float) -> list[float]:
    """Pure. The restarts inside the last hour."""
    return [t for t in hist or [] if now - t < CAP[1]]


def _load(p: Path) -> dict:
    try:
        d = json.loads(p.read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(p: Path, d: dict) -> None:
    from agentrykit import util
    p.parent.mkdir(parents=True, exist_ok=True)
    util.atomic_write(p, json.dumps(d, indent=1, sort_keys=True) + "\n")


GONE = ("You are the {role} of {project}. Your chat had exited, so it was started again. This is your same chat, resumed. "
        "Read your handover or notes file and the channel since your last post, then carry on.")


def solo_roles(cfg: dict) -> set[str]:
    """The roles that run a chat of their own, minus the top chat (cockpit.keep_top brings that one back)."""
    from agentrykit import roles as R
    return {r for r, v in (cfg.get("roles") or {}).items()
            if ((v or {}).get("kind") or R.DEFAULTS.get(r, {}).get("kind", "team")) == "solo"} - {R.top_role(cfg)}


def keep_chats(root: Path, cfg: dict, state: Path, *, now: float | None = None, panes=None, start=None) -> list[str]:
    """One look at the roles' own chats. Seams for tests: panes() -> chatpane.chat_panes; start(role, panes)."""
    from agentrykit import account as A
    from agentrykit import chatpane as CP
    now = time.time() if now is None else now
    ps = (panes or (lambda: CP.chat_panes(cfg)))()
    f = Path(state) / "keep-chats.json"
    old = _load(f)
    if ps is None:                         # no cockpit: a stopped team stays stopped, and starts from a clean slate
        if old:
            _save(f, {})
        return []
    roles = solo_roles(cfg)
    live = {r for r in roles if any(not p["dead"] for p in ps.get(r, []))}
    seen = (set(old.get("seen") or []) | live) & roles
    gone = seen - live
    hist = {r: recent(ts, now) for r, ts in (old.get("restarts") or {}).items()}
    start = start or (lambda role, mine: CP.start_chat(
        root, cfg, state, role, A.resolve(cfg), GONE.format(role=role, project=root.name), mine))
    given_up = {r for r in old.get("given_up") or [] if r in gone and len(hist.get(r, [])) >= CAP[0]}
    did = []
    for role in sorted(gone & set(old.get("gone") or [])):
        if len(hist.get(role, [])) >= CAP[0]:
            if role not in given_up:
                given_up.add(role)
                did.append(f"{role}: died {CAP[0]} times this hour; left alone (ak lead restart {role})")
            continue
        try:
            start(role, ps.get(role, []))
            did.append(f"{role}: its chat had exited; started again (same chat)")
        except Exception as e:  # noqa: BLE001 - say it, try again at the next look
            did.append(f"{role}: its chat had exited; the restart failed ({type(e).__name__}: {e})")
        hist.setdefault(role, []).append(now)
    new = {"seen": sorted(seen), "gone": sorted(gone), "restarts": {r: t for r, t in hist.items() if t},
           "given_up": sorted(given_up)}
    if new != old:
        _save(f, new)
    return did


def keep_home(now: float, dry: bool = False, *, pane=None, session=None, start=None, new=None) -> list[str]:
    """Home's main chat is not running though Home is up: start it again in its place, same chat."""
    from agentrykit import account as A
    from agentrykit import chatpane as CP
    from agentrykit import home as H
    from agentrykit import profile as P
    from agentrykit import share
    p = (pane or CP.home_pane)()
    if p and not p["dead"] or not (session or H.has_session)():
        return []                          # it runs, or Home is down (ak home down): it stays down
    prof = P.load(warn=[])
    if not p and share.live_chat(H.home_dir(), prof, "main"):
        return []                          # open outside its pane: never open it twice
    f = H.home_dir() / "keep-home.json"
    hist = recent(_load(f).get("restarts"), now)
    if len(hist) >= CAP[0]:
        return [f"main chat: it was not running, but it was started again {CAP[0]} times this hour; left alone"]
    if dry:
        return ["main chat: it was not running -> would start it again (same chat)"]
    try:
        to = A.resolve(prof)
        msg = CP.HOME_GONE.format(to=to)
        (start or CP.restart_home)(p, to, msg) if p else (new or CP.start_home)(to, msg)
        said = f"main chat: it was not running -> started it again on {to} (same chat)"
    except Exception as e:  # noqa: BLE001
        said = f"main chat: start failed ({type(e).__name__}: {e})"
    _save(f, {"restarts": [*hist, now]})
    return [said]


def _cmd(a) -> int:
    from agentrykit import account as A
    from agentrykit import board as B
    from agentrykit import chatpane as CP
    from agentrykit import roles as R
    root = B.project_root()
    cfg = B.kit_config(root)
    state = B.kit_state_dir(root, cfg)
    if a.lcmd == "adopt":
        from agentrykit import adopt as AD
        return AD.cmd(a, root, cfg, state)
    if a.role == R.top_role(cfg):
        from agentrykit import cockpit as CK
        print(CK.restart_top(root, cfg, message_file=a.message_file))
        return 0
    if a.role not in (cfg.get("roles") or {}):
        print(f"ak lead: no role {a.role!r} here", file=sys.stderr)
        return 2
    ps = CP.chat_panes(cfg)
    if ps is None:
        print("ak lead: the cockpit isn't running (ak up)", file=sys.stderr)
        return 2
    mine = ps.get(a.role, [])
    account = next((p["account"] for p in mine if p["account"] and A.is_allowed(cfg, p["account"])), "") or A.resolve(cfg)
    CP.start_chat(root, cfg, state, a.role, account,
                  Path(a.message_file).read_text() if a.message_file else CP.RESTART_MESSAGE, mine)
    print(f"{a.role}: restarted (same chat)")
    return 0


# ---------------------------------------------------------------- choosing who answers

_now: OneLogin | None = None       # the answer in use
_from = ""                         # the add-on folder in use ("" = none)
_mark: tuple | None = None         # setting() + the folder's state when it was chosen
problem = ""                       # why the add-on that was asked for is not in use


def setting() -> str:
    """The profile's kit.addon, expanded ($AGENTRYKIT_ADDON, when set, wins: tests and one-off runs). Read here, not
    through profile.py: config.py needs it while it loads."""
    from agentrykit import util
    once = os.environ.get("AGENTRYKIT_ADDON")
    if once is not None:
        return os.path.normpath(_x(once)) if once.strip() else ""
    env = os.environ.get("AGENTRYKIT_PROFILE")
    p = Path(env) if env else util.xdg_config_home() / util.APP / "profile.toml"
    try:
        v = (tomllib.loads(p.read_text()).get("kit") or {}).get("addon")
    except (OSError, ValueError, AttributeError):
        return ""
    return os.path.normpath(_x(v)) if isinstance(v, str) and v.strip() else ""


def _stamp(d: str) -> tuple:
    """The folder's code as it is now: names and times of its modules."""
    try:
        with os.scandir(Path(d) / "agentrykit") as it:
            return tuple(sorted((e.name, e.stat().st_mtime_ns) for e in it if e.name.endswith(".py")))
    except OSError:
        return ()


def _unfit(d: str) -> str:
    """Why this folder is not used ("" = fine). Its code runs as you, so it must be yours alone (mode 700)."""
    top = Path(d)
    try:
        st = top.stat()
        if st.st_uid != os.getuid() or st.st_mode & 0o077:
            return f"{top} is not private to you (chmod 700)"
        if not (top / "agentrykit" / f"{ADDON}.py").is_file():
            return f"{top} has no agentrykit/{ADDON}.py"
        keys = top / "agentrykit" / f"{KEYS}.py"
        if keys.is_file() and "\nAFTER" not in keys.read_text():
            return f"{top} is for an older kit: upgrade it together with the kit"
    except OSError as e:
        return f"{e.filename or top}: {e.strerror or e}"
    return ""


def _use(d: str) -> None:
    import agentrykit
    agentrykit.__path__.insert(0, str(Path(d) / "agentrykit"))
    importlib.invalidate_caches()


def _drop(d: str) -> None:
    """Forget everything loaded from the folder, so the kit's own modules load instead."""
    import agentrykit
    inside = str(Path(d) / "agentrykit")
    agentrykit.__path__[:] = [p for p in agentrykit.__path__ if p != inside]
    for name, mod in list(sys.modules.items()):
        if name.startswith("agentrykit.") and os.path.dirname(getattr(mod, "__file__", None) or "") == inside:
            del sys.modules[name]
            if getattr(agentrykit, name.split(".", 1)[1], None) is mod:
                delattr(agentrykit, name.split(".", 1)[1])
    importlib.invalidate_caches()


def _prepare() -> None:
    """Once per process: put the add-on's folder first, when one is set and fit."""
    global _from, _mark, problem
    if _mark is not None:
        return
    d = setting()
    _mark = (d, _stamp(d) if d else ())
    if not d:
        return
    problem = _unfit(d)
    if not problem:
        _from = d
        _use(d)


def _import(name: str):
    """agentrykit.<name> from the add-on, else from the kit; None when neither has it."""
    global _from, problem
    _prepare()
    full = f"agentrykit.{name}"
    while True:
        try:
            return importlib.import_module(full)
        except Exception as e:  # noqa: BLE001 - an add-on that does not load must not stop the kit
            if isinstance(e, ModuleNotFoundError) and e.name == full:
                return None
            problem = problem or f"{_from or 'the kit'}: {name} does not load ({type(e).__name__}: {e})"
            if not _from:
                return None
            _drop(_from)
            _from = ""


def config_keys() -> tuple[dict, dict, tuple, dict]:
    """(config keys, section titles, profile keys, where a new section goes) the add-on brings; config.py puts them into its schema."""
    mod = _import(KEYS)
    return (dict(mod.FIELDS), dict(mod.HELP), tuple(mod.PROFILE), dict(mod.AFTER)) if mod else ({}, {}, (), {})


def get() -> OneLogin:
    """Who answers in this process."""
    global _now, _from, problem
    while _now is None:
        mod = _import(ADDON)
        if mod is None:
            _now = OneLogin()
            break
        try:
            _now = mod.Logins()
        except Exception as e:  # noqa: BLE001
            problem = problem or f"{_from or 'the kit'}: {ADDON} does not start ({type(e).__name__}: {e})"
            if not _from:
                _now = OneLogin()
                break
            _drop(_from)
            _from = ""
    return _now


def folder() -> str:
    """The add-on folder in use ("" = none)."""
    get()
    return _from


def changed() -> bool:
    """The setting or the add-on's code is not what this process started with (a long-running one restarts then)."""
    if _mark is None:
        return False
    d = setting()
    return (d, _stamp(d) if d else ()) != _mark


def doctor(tree: dict) -> list[tuple[str, str, str, str]]:
    """`ak doctor`'s lines: the login, is the add-on in use, then what the one in use says."""
    who = get()
    d, out = setting(), []
    if problem:
        out.append(("fail", "add-on", f"{problem}: not in use; the kit runs on {who.name}",
                    "fix the folder, or turn it off: ak profile set kit.addon \"\""))
    elif d:
        out.append(("ok", "add-on", f"{d}: {who.name}", ""))
    return who.doctor_dirs(tree) + out + who.doctor(tree)


def register(sub) -> None:
    get().register(sub)


_prepare()
