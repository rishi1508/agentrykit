"""`ak init`: set a project up for AgentryKit.

Detection does the work (`detect.py`); the profile (`profile.py`) answers the personal questions. A
first run asks at most two things (the gate when detection is unsure; which roles, one pre-ticked list,
when there is no profile yet), a terminal-less or `--yes` run asks nothing, and `--ask-all` walks every setting.

`plan_init` is pure: it turns the sources into a config tree, the questions left and the lines to
print. `run_init` asks, writes and returns in seconds. Re-running is idempotent.

`.agentrykit/` is local to this laptop: init adds it to `.git/info/exclude` and never commits it, so
`git status` stays clean. A team shares its setup through `AGENTRYKIT.md` (`teamfile.py`, `ak share`),
which init reads when it is there. The gate is not run during init: a background check starts (when
its commands are approved) and `ak doctor` shows the result; the first merge runs the gate anyway.
"""
from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import subprocess
import sys
import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import config as C
from . import detect as D
from . import profile as P
from . import teamfile as TF
from . import util

RULES_STARTER = """# Rules (read by number, never whole)
1. Work only in your own worktree (`ak wt new T-n`).
2. Merge only through `ak merge`.
3. Run `git diff --cached --stat` before every commit.
4. Heavy work (tests, builds) only through `ak slot run -- <cmd>`.
5. Never kill by pattern; kill only process ids you started.
6. Delete only exact paths, after listing them: a literal path or `"${S:?}"/name`, never `$S/name` (that stops the chat on a question).
7. Plan in hours, not days.
8. Never push, tag, release or deploy unless the config names the command and the top chat (the assistant, or the lead) says so.
9. Never ask the owner directly unless you are the top chat (the assistant, or the lead): block the ticket with your question and your default.
"""

USER_TYPE_HELP = {
    "solo": "a developer running agents on your own project",
    "lead": "you run a team of agents (and maybe people) and review their work",
    "owner": "you are not technical; you talk only to one chat, the project's Assistant",
    "member": "you are joining a project whose team shares its setup in AGENTRYKIT.md",
}

# what each kind of user starts with (any higher source wins).
USER_TYPE_DEFAULTS: dict[str, dict] = {
    "solo": {"roles": ["assistant", "developer", "reviewer"], "lead.mode": "chat", "report.style": "plain"},
    "lead": {"roles": ["lead", "developer", "reviewer"], "lead.mode": "chat", "report.style": "short"},
    "owner": {"roles": ["assistant", "lead", "developer", "reviewer"], "lead.mode": "chat", "report.style": "plain"},
}
Q_GATE = "Command that must pass before a merge"
Q_KEY = "Ticket key (tickets show as KEY-1, KEY-2 …)"
Q_ROLES = "Roles (Enter keeps the ticked ones; type numbers or names to tick/untick)"
ROLES_HEAD = "Which roles? The top chat (assistant, else lead) always runs; tick lead too for a separate team lead."
EXCLUDE_LINE = "/.claude/agents/agentrykit-*.md"   # same line launch.py writes
KIT_EXCLUDE_LINE = "/.agentrykit/"                   # the kit's folder is local, never committed
WELCOME = ("Welcome to AgentryKit: a small team of Claude chats for this repo, working from a ticket board.\n"
           "Setup is a question or two and takes seconds. Nothing is committed and nothing runs until `ak up`.")
GATE_FILE = "gate-check.json"
Q_SAMPLE = "Add a sample ticket so you can watch the team work"
SAMPLE = ("Sample: say what this project does",
          "Read the README and the main folders, then write in a note on this ticket what the project does and "
          "how to run its tests. No code changes.")
MAX_LINES = 25
GIT_FIRST = "Run `git init` and make one commit first"


@dataclass
class Question:
    key: str
    prompt: str
    default: str


@dataclass
class InitPlan:
    tree: dict
    text: str
    questions: list[Question] = field(default_factory=list)
    lines: list[str] = field(default_factory=list)
    member: bool = False
    cap_detected: bool = False       # roles.developer.cap came from detection (so the gate time may lower it)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _has(tree: dict, key: str) -> bool:
    try:
        C._get_in(tree, key)
        return True
    except KeyError:
        return False


def _role_names(src: dict) -> list[str] | None:
    r = src.get("roles")
    if isinstance(r, list):
        return list(r)
    if isinstance(r, dict) and r:
        return list(r["enabled"]) if "enabled" in r and isinstance(r["enabled"], list) else list(r)
    return None


def _role_tables(src: dict) -> dict:
    r = src.get("roles")
    return {n: b for n, b in r.items() if isinstance(b, dict)} if isinstance(r, dict) else {}


def _no_roles(src: dict) -> dict:
    return {k: v for k, v in src.items() if k != "roles"}


def plan_init(root: Path, flags: dict, profile: dict, det: D.Detection, existing: dict) -> InitPlan:
    """Build the config tree by precedence: --set > --from > existing > answers > profile
    > detection > user_type defaults > schema default. Writes nothing."""
    root = Path(root)
    sets, frm = flags.get("set") or {}, flags.get("from") or {}
    answers = flags.get("answers") or {}
    shared = flags.get("shared") or {}      # the team's AGENTRYKIT.md (below this laptop's own config)
    existing = C._migrate(existing) if existing else {}
    high = (sets, frm, existing, shared)    # sources above the answers

    joining = not flags.get("has_state") and not sets and not frm and not flags.get("ask_all")
    asked = next((C._get_in(x, "project.user_type") for x in (sets, frm) if _has(x, "project.user_type")), None)
    if existing and (joining or asked == "member"):
        tree = C._deep_merge(C.default_tree(roles=()), existing)
        roles = ", ".join(tree.get("roles") or {}) or "none"
        return InitPlan(tree=tree, text="", member=True,
                        lines=[f"Joined {C._get_in(tree, 'project.name', root.name)}: config found in .agentrykit/, "
                               "nothing to change in the repo.", f"  roles   {roles}"])

    # who is this for
    ut, ut_src = "solo", "assumed"
    for src, name in ((sets, "--set"), (frm, "--from"), (existing, "the repo's config"),
                      (answers, "your answer"), (profile, "your profile")):
        if _has(src, "project.user_type"):
            ut, ut_src = C._get_in(src, "project.user_type"), name
            break
    if ut == "member":
        if not existing and not shared:
            return InitPlan(tree={}, text="", errors=[
                f"user_type member joins a project whose team shares its setup in {TF.NAME}; there is none here "
                "(ask your lead to run `ak share` and commit it, or pick solo, lead or owner)"])
        if existing:
            ut = C._get_in(C._deep_merge(C.default_tree(roles=()), existing), "project.user_type")
    ud = USER_TYPE_DEFAULTS.get(ut, USER_TYPE_DEFAULTS["solo"])

    tree = C.default_tree(roles=())
    for k in ("lead.mode", "report.style"):
        C._set_in(tree, k, ud[k])
    for k, f in det.values.items():
        if C.field_for(k) and not k.startswith("roles."):
            C._set_in(tree, k, f.value)
    tree = C._deep_merge(tree, _no_roles(profile))
    tree = C._deep_merge(tree, _no_roles(answers))
    for src in reversed(high):
        tree = C._deep_merge(tree, _no_roles(src))
    C._set_in(tree, "project.user_type", ut)
    from . import logins
    logins.get().fill(tree, det.values, lambda k: _has(sets, k))     # no login = no chat starts

    # roles: the names from the highest source that names them; tables from every source that has them
    named = next((n for n in (_role_names(sets), _role_names(frm), _role_names(existing),
                              _role_names(shared), _role_names(answers)) if n), None)
    names = named or _role_names(profile) or list(ud["roles"])
    if named and ut_src == "assumed" and {"assistant", "lead"} <= set(named):
        ut, ut_src = "owner", "your roles"   # an assistant above a lead means you talk only to it
        C._set_in(tree, "project.user_type", ut)
    if ut == "owner" and "assistant" not in names:
        names = ["assistant", *names]   # an owner talks only to the assistant, so it is always there
    cap_src = next((s for s in (sets, frm, existing, shared) if "cap" in (_role_tables(s).get("developer") or {})),
                   None)
    roles: dict = {}
    for n in names:
        r = {k: v for k, v in C.role_defaults(n).items() if k in ("kind", "cap", "autocompact")}
        for src in (shared, existing, frm, sets):
            r.update(_role_tables(src).get(n) or {})
        roles[n] = r
    cap_detected = False
    if "developer" in roles and cap_src is None and det.value("roles.developer.cap") is not None:
        roles["developer"]["cap"] = min(int(det.value("roles.developer.cap")), int(C._get_in(tree, "limits.max_chats")))
        cap_detected = True
    tree["roles"] = roles
    tree = C._migrate_top_role(tree)   # solo: the top chat is the assistant
    roles = tree["roles"]
    if not ({"lead", "assistant"} & set(roles)) and not any(_has(s, "lead.mode") for s in high):
        C._set_in(tree, "lead.mode", "none")

    # questions (asked only in a terminal without --yes; otherwise the defaults stand)
    qs: list[Question] = []
    if "commands.gate" in det.questions and not any(_has(s, "commands.gate") for s in (*high, answers)):
        qs.append(Question("commands.gate", Q_GATE, str(C._get_in(tree, "commands.gate", ""))))
    from agentrykit import board as B
    if not C._get_in(tree, "project.ticket_key", ""):   # written once (kept if the name changes); asked by --ask-all
        C._set_in(tree, "project.ticket_key", B.derive_key(C._get_in(tree, "project.name", root.name)))
    if not profile and ut_src == "assumed" and not named:
        qs.append(Question("roles", Q_ROLES, ", ".join(names)))   # replaces "how will you use this?"

    tree = _order(tree)
    errors, warnings = C.validate(tree)
    return InitPlan(tree=tree, text=C.dumps(tree), questions=qs, lines=_summary(tree, det, ut, ut_src),
                    cap_detected=cap_detected, errors=errors, warnings=warnings)


def _src(det: D.Detection, key: str) -> str:
    f = det.values.get(key)
    if not f:
        return ""
    conf = "" if f.confidence == "high" else f", {f.confidence} confidence"
    return f"  ({f.source}{conf})"


def _summary(tree: dict, det: D.Detection, ut: str, ut_src: str) -> list[str]:
    g = lambda k, d="": C._get_in(tree, k, d)  # noqa: E731
    dev = (tree.get("roles", {}).get("developer") or {}).get("cap")
    lines = [
        f"AgentryKit for {g('project.name')}",
        f"  stack     {g('project.stack')}{_src(det, 'project.stack')}",
        f"  gate      {g('commands.gate') or '(none)'}{_src(det, 'commands.gate')}",
        f"  setup     {g('commands.worktree_setup') or '(none)'}",
        f"  branch    {g('project.main_branch')}   prompts call you \"{g('project.owner') or 'the owner'}\"",
        f"  tickets   {g('project.ticket_key') or 'T'}-1, {g('project.ticket_key') or 'T'}-2 … (change it in settings)",
        f"  machine   {g('system.cores')} cores, {g('system.ram_gb')} GB: {g('limits.max_chats')} chats at once, "
        f"{dev if dev is not None else '-'} developers, {g('limits.heavy_slots')} heavy slot(s)",
        f"  you       {ut} ({ut_src}): roles {', '.join(tree.get('roles') or {}) or 'none'}; "
        f"report {g('report.style')}",
    ]
    lines += [f"  note: {n}" for n in det.notes[:3]]
    return lines


# ---------- asking ----------

class Asker:
    """Asks questions on a terminal, or answers them from defaults."""

    def __init__(self, interactive: bool, inp: Callable[[str], str] = input, say: Callable[[str], Any] = print):
        self.interactive = interactive
        self.inp = inp
        self.say = say

    def ask(self, question: str, default: str, check: Callable[[str], str | None] | None = None) -> str:
        if not self.interactive:
            return default
        while True:
            shown = default if default != "" else "none"
            try:
                ans = self.inp(f"{question} [{shown}]: ").strip()
            except EOFError:
                ans = ""
            if ans == "":
                ans = default
            elif ans == "-":
                ans = ""          # '-' clears a default
            err = check(ans) if check else None
            if not err:
                return ans
            self.say(f"  {err}")

    def choose(self, question: str, options: tuple[str, ...] | list[str], default: str,
               helps: dict[str, str] | None = None) -> str:
        if not self.interactive:
            return default
        if helps:
            for i, o in enumerate(options, 1):
                self.say(f"  {i}. {o:<8} {helps.get(o, '')}")
        while True:
            a = self.ask(question, default)
            if a.isdigit() and 1 <= int(a) <= len(options):
                return options[int(a) - 1]
            if a in options:
                return a
            self.say(f"  pick one of: {', '.join(options)} (or its number)")

    def yes_no(self, question: str, default: bool) -> bool:
        a = self.ask(question + " (y/n)", "y" if default else "n",
                     check=lambda s: None if s.lower() in ("y", "yes", "n", "no") else "answer y or n")
        return a.lower() in ("y", "yes")

    def pick(self, question: str, options: list[tuple[str, str]], ticked: list[str],
             locked: tuple[str, ...] = (), head: str = "") -> list[str]:
        """One pre-ticked multi-select: Enter accepts; numbers or names toggle (several at once)."""
        if not self.interactive:
            return list(ticked)
        names = [n for n, _ in options]
        chosen = set(ticked)
        if head:
            self.say(head)
        for i, (n, h) in enumerate(options, 1):
            self.say(f"  {i:>2} [{'x' if n in chosen else ' '}] {n:<11} {h}")
        while True:
            shown = ", ".join(n for n in names if n in chosen)
            a = self.ask(question, shown)
            toks = _split(a)
            if a == shown or not toks:
                return [n for n in names if n in chosen]
            bad = [t for t in toks if not (t in names or (t.isdigit() and 1 <= int(t) <= len(names)))]
            if bad:
                self.say(f"  unknown: {', '.join(bad)}; use a number 1-{len(names)} or a role name")
                continue
            for t in toks:
                n = names[int(t) - 1] if t.isdigit() else t
                if n in locked:
                    self.say(f"  {n} always runs")
                else:
                    chosen ^= {n}

    def listing(self, question: str, default: list[str], allowed: tuple[str, ...] | None = None) -> list[str]:
        def check(a: str) -> str | None:
            bad = [x for x in _split(a) if allowed and x not in allowed]
            return f"unknown: {', '.join(bad)}; choose from {', '.join(allowed or ())}" if bad else None
        return _split(self.ask(question, ", ".join(default), check))


def _split(s: str) -> list[str]:
    return [x.strip() for x in re.split(r"[,\s]+", s) if x.strip()]


def _int_check(lo: int, hi: int) -> Callable[[str], str | None]:
    def check(a: str) -> str | None:
        return None if a.isdigit() and lo <= int(a) <= hi else f"a whole number {lo}-{hi}"
    return check


def _key_check(v: str) -> str | None:
    from agentrykit import board as B
    return None if B.KEY_RE.fullmatch(v.strip().upper()) else "letters and digits, a letter first, at most 16"


def ask_questions(plan: InitPlan, asker: Asker) -> dict:
    """The 0-2 questions -> an answers tree for plan_init."""
    out: dict = {}
    for q in plan.questions:
        if q.key == "roles":
            from . import roles as R
            opts = [(n, R.DEFAULTS[n]["summary"]) for n in C.ALL_ROLES]
            top = R.top_role({"roles": dict.fromkeys(_split(q.default))})
            out["roles"] = asker.pick(q.prompt, opts, _split(q.default), locked=(top,), head=ROLES_HEAD)
        elif q.key == "project.ticket_key":
            C._set_in(out, q.key, asker.ask(q.prompt, q.default, _key_check).strip().upper())
        else:
            C._set_in(out, q.key, asker.ask(q.prompt, q.default))
    return out


def ask_all(root: Path, tree: dict, asker: Asker) -> dict:
    """`--ask-all`: every setting, with the planned tree as the defaults."""
    t = C._deep_merge({}, tree)
    d = lambda k: C._get_in(t, k, C.field_for(k).default if C.field_for(k) else "")  # noqa: E731
    s = lambda k, v: C._set_in(t, k, v)  # noqa: E731
    say = asker.say
    say("AgentryKit setup. Press Enter to keep the value in [brackets]; type - to clear it.")
    ut = asker.choose("You are", C.USER_TYPES[:3], d("project.user_type"), USER_TYPE_HELP)
    s("project.user_type", ut)
    s("project.name", asker.ask("Project name", d("project.name")))
    from agentrykit import board as B
    s("project.ticket_key", asker.ask(Q_KEY, d("project.ticket_key") or B.derive_key(d("project.name")),
                                      _key_check).strip().upper())
    s("project.owner", asker.ask("How should agents refer to the person in charge (a name or role, not an email)",
                                 d("project.owner")))
    s("project.main_branch", asker.ask("Main branch", d("project.main_branch")))
    stack = asker.choose("Stack", C.STACKS, d("project.stack"))
    if stack != d("project.stack"):
        for k, f in D.detect_commands(root, stack).items():
            if C.field_for(k):
                s(k, f.value)
    s("project.stack", stack)
    for key, q in (("lint", "Lint command"), ("test", "Test command"), ("build", "Build command"),
                   ("targeted_test", "Run a few tests ({files} = paths)"),
                   ("worktree_setup", "Set up a new worktree (install deps)"),
                   ("gate", "Gate: must pass before anything lands on main"),
                   ("release", "Release command (empty = nobody may release)"),
                   ("deploy", "Deploy command (empty = nobody may deploy)")):
        s(f"commands.{key}", asker.ask(q, d(f"commands.{key}")))
    say("Roles  core: " + ", ".join(C.CORE_ROLES) + "  optional: " + ", ".join(C.OPTIONAL_ROLES))
    names = asker.listing("Roles to enable", list(t.get("roles") or {}))
    for n in names:
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,31}", n):
            raise C.ConfigError(f"bad role name {n!r}")
    old = t.get("roles") or {}
    t["roles"] = {n: old.get(n) or {k: v for k, v in C.role_defaults(n).items() if k in ("kind", "cap", "autocompact")}
                  for n in names}
    s("lead.mode", asker.choose("Lead mode (chat = a lead chat reviews; none = you review)", ("chat", "none"),
                                d("lead.mode") if {"lead", "assistant"} & set(names) else "none"))
    s("limits.max_chats", int(asker.ask("Most chats at once (all roles)", str(d("limits.max_chats")), _int_check(1, 64))))
    s("limits.heavy_slots", int(asker.ask("Heavy jobs (tests/builds) at once", str(d("limits.heavy_slots")),
                                          _int_check(1, 32))))
    s("models.default", asker.ask("Default model", d("models.default")))
    s("models.effort", asker.choose("Default effort", C.EFFORTS, d("models.effort")))
    s("models.clear_ticket_model", asker.ask("Model for small, clear tickets", d("models.clear_ticket_model")))
    from . import logins
    logins.get().ask(asker, d, s)
    s("budget.pace_target_pct", int(asker.ask("Use at most this % of each usage window",
                                              str(d("budget.pace_target_pct")), _int_check(1, 100))))
    need = asker.listing("Needs your OK", [k for k in C.APPROVAL_KEYS if d(f"approvals.{k}")], allowed=C.APPROVAL_KEYS)
    for k in C.APPROVAL_KEYS:
        s(f"approvals.{k}", k in need)
    s("schedule.timezone", asker.ask("Time zone", d("schedule.timezone"),
                                     lambda a: None if D.valid_timezone(a) else "not a known IANA zone, e.g. Europe/Berlin"))
    s("schedule.quiet_hours", asker.ask("Quiet hours, no alerts (HH:MM-HH:MM, - for none)", d("schedule.quiet_hours"),
                                        lambda a: None if re.fullmatch(C.HHMM_RANGE_RE, a) else "use HH:MM-HH:MM"))
    s("report.style", asker.choose("Report style", ("plain", "short", "detailed"), d("report.style")))
    return _order(t)


# ---------- answers files and --set ----------

def _order(tree: dict) -> dict:
    """Schema order inside each section, so re-runs produce stable files and small diffs."""
    out: dict = {}
    for key in C.SCHEMA:
        sec, k = key.split(".", 1)
        if sec in tree and isinstance(tree[sec], dict) and k in tree[sec]:
            out.setdefault(sec, {})[k] = tree[sec][k]
    out["roles"] = {n: {k: r[k] for k in C.ROLE_SCHEMA if k in r} | {k: v for k, v in r.items() if k not in C.ROLE_SCHEMA}
                    for n, r in (tree.get("roles") or {}).items()}
    for sec, body in tree.items():
        if sec == "roles":
            continue
        if isinstance(body, dict):
            for k, v in body.items():
                out.setdefault(sec, {}).setdefault(k, v)
        else:
            out[sec] = body
    return out


def parse_sets(items: list[str]) -> dict:
    tree: dict = {}
    for it in items or []:
        if "=" not in it:
            raise C.ConfigError(f"--set needs key=value, got {it!r}")
        k, v = it.split("=", 1)
        k = k.strip()
        if k == "roles":
            tree["roles"] = _split(v)
            continue
        if C.field_for(k) is None:
            raise C.ConfigError(f"unknown key {k!r} (see `ak config keys`)")
        C._set_in(tree, k, C.parse_value(k, v))
    return tree


FLAT_ALIASES = {
    "project": "project.name", "name": "project.name", "report_style": "report.style",
    "pace": "budget.pace_target_pct", "pace_target_pct": "budget.pace_target_pct",
    "lead_mode": "lead.mode", "model": "models.default", "effort": "models.effort",
    "release": "commands.release", "deploy": "commands.deploy",
}


def _flat_key(k: str) -> str | None:
    """Map a flat answer key (owner, max_chats, gate, quiet_hours...) to its schema key."""
    from . import logins
    names = {**FLAT_ALIASES, **logins.get().answer_names}
    if k in names:
        return names[k]
    hits = [key for key in C.SCHEMA if key.split(".", 1)[1] == k]
    return hits[0] if len(hits) == 1 else None


def normalize_answers(data: dict) -> dict:
    """Answers may be a partial config.toml ([project] name = ...) or flat (project = ..., max_chats = ...),
    or both. `roles` is a list of role names or [roles.<name>] tables; `approvals` may be a list of the
    actions that need the owner's OK."""
    out: dict = {}
    for k, v in data.items():
        if isinstance(v, dict) and k != "approvals":
            out = C._deep_merge(out, {k: v})
        elif k == "roles":
            out["roles"] = list(v) if isinstance(v, list) else v
        elif k == "approvals":
            if isinstance(v, list):
                bad = [x for x in v if x not in C.APPROVAL_KEYS]
                if bad:
                    raise C.ConfigError(f"approvals: unknown {', '.join(bad)}")
                out["approvals"] = {a: a in v for a in C.APPROVAL_KEYS}
            else:
                out["approvals"] = v
        else:
            key = _flat_key(k)
            if key is None:
                raise C.ConfigError(f"unknown answer {k!r} (see `ak config keys`)")
            C._set_in(out, key, v)
    return out


def load_answers(path: str) -> dict:
    try:
        data = tomllib.loads(Path(path).read_text())
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise C.ConfigError(f"--from {path}: {e}") from None
    return normalize_answers(data)


# ---------- writing ----------

def install_extras(root: Path, tree: dict, say: Callable[[str], Any], rules_text: str = "") -> list[Path]:
    """Role files, rules.md (the team's rules from AGENTRYKIT.md when given), .gitignore and the guard hook.
    Never overwrites edited files."""
    written: list[Path] = []
    kd = util.kit_dir(root)
    try:
        from . import roles as R
        written += R.install(root, list(tree.get("roles") or {}))
    except ImportError:
        pass
    rules = kd / "rules.md"
    if not rules.exists():
        tpl = Path(__file__).resolve().parent / "templates" / "rules.md"
        util.atomic_write(rules, rules_text or (tpl.read_text() if tpl.is_file() else RULES_STARTER))
        written.append(rules)
    gi = kd / ".gitignore"
    if not gi.exists():
        util.atomic_write(gi, "# local, per-machine files\n*.lock\nlocal.toml\n")
        written.append(gi)
    try:
        from . import guard
        f, changed = guard.install(root)
        if changed:
            written.append(f)
    except Exception as e:   # noqa: BLE001 - a guard problem must not break init; doctor reports it
        say(f"warning: guard not installed: {e} (run `ak guard install`; `ak doctor` checks it)")
    return written


def _exclude_file(root: Path) -> Path | None:
    r = util.run(["git", "-C", str(root), "rev-parse", "--git-common-dir"])
    if r.returncode != 0:
        return None
    common = Path(r.stdout.strip())
    return (common if common.is_absolute() else root / common) / "info" / "exclude"


def add_exclude(root: Path) -> bool:
    """Keep the kit's files out of git, on this laptop only: lines in <git common dir>/info/exclude
    (never the repo's .gitignore). -> True when a line was added."""
    f = _exclude_file(root)
    if f is None:
        return False
    have = f.read_text() if f.is_file() else ""
    missing = [x for x in (EXCLUDE_LINE, KIT_EXCLUDE_LINE) if x not in have.splitlines()]
    if not missing:
        return False
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(have + ("" if not have or have.endswith("\n") else "\n") + "".join(x + "\n" for x in missing))
    return True


def kit_tracked(root: Path) -> list[str]:
    """Files under .agentrykit/ that git tracks (a repo set up before the kit's folder went local)."""
    r = util.run(["git", "-C", str(root), "ls-files", "--", util.KIT_DIR])
    return [x for x in r.stdout.splitlines() if x.strip()] if r.returncode == 0 else []


def untrack_kit(root: Path) -> str:
    """`git rm -r --cached .agentrykit` (the files stay on disk) and keep it out from now on. Staged, not
    committed: the person commits it with their next change."""
    r = util.run(["git", "-C", str(root), "rm", "-r", "-q", "--cached", "--", util.KIT_DIR])
    if r.returncode != 0:
        return f"git rm --cached failed: {(r.stderr or r.stdout).strip()[:160]}"
    add_exclude(root)
    return (f"untracked {util.KIT_DIR}/ (still on disk, now in .git/info/exclude); commit the removal, and "
            f"`ak share` writes {TF.NAME} for the team")


# ---------- the gate check, off the init path ----------

def gate_check_file(root: Path) -> Path:
    return util.state_dir(root) / GATE_FILE


def gate_check(root: Path, gate: str | None = None) -> dict:
    """The last background gate check ({} when none, or when it checked another gate command)."""
    try:
        d = json.loads(gate_check_file(root).read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(d, dict) or (gate is not None and d.get("gate") != gate):
        return {}
    if d.get("status") == "running" and d.get("pid") and not _alive(int(d["pid"])):
        d["status"] = "stopped"
    return d


def gate_check_text(d: dict) -> str:
    st = d.get("status", "")
    if st == "pass":
        return f"pass {float(d.get('secs') or 0):.0f}s"
    if st == "running":
        return "checking in the background"
    if st in ("fail", "timeout"):
        return f"{st} (log {d.get('log', '')})"
    return st


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def run_gate_check(root: Path, tree: dict, verify=None) -> dict:
    """Run setup + gate once on HEAD and record the result in the state dir (what `ak doctor` shows)."""
    verify = verify or D.verify_gate
    gate = C._get_in(tree, "commands.gate", "")
    setup = C._get_in(tree, "commands.worktree_setup", "")
    f = gate_check_file(root)
    util.atomic_write(f, json.dumps({"status": "running", "gate": gate, "setup": setup, "pid": os.getpid(),
                                     "at": time.time()}))
    status, secs, log = verify(root, setup, gate, float(C._get_in(tree, "init.verify_timeout_min", 10)))
    d = {"status": status, "secs": secs, "log": log, "gate": gate, "setup": setup, "at": time.time()}
    util.atomic_write(f, json.dumps(d))
    return d


def start_gate_check(root: Path) -> None:
    """Start the check detached (its own session, low priority); init does not wait for it."""
    cmd = [sys.executable, "-m", "agentrykit", "init", "--check-gate", "--dir", str(root)]
    try:
        subprocess.Popen(cmd, cwd=str(root), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True,
                         preexec_fn=(lambda: os.nice(10)) if hasattr(os, "nice") else None)
    except OSError:
        pass


def _gate_plan(root: Path, tree: dict, existing: dict, flags: dict) -> tuple[str, bool]:
    """-> (what to record in commands.gate_verified, start the background check?). Never runs the gate."""
    gate = C._get_in(tree, "commands.gate", "")
    setup = C._get_in(tree, "commands.worktree_setup", "")
    old = C._get_in(existing, "commands.gate_verified", "") if existing else ""
    if existing and old and not old.startswith(("fail", "timeout", "skipped")) \
            and C._get_in(existing, "commands.gate", None) == gate \
            and C._get_in(existing, "commands.worktree_setup", "") == setup:
        return old, False                       # already checked; a re-run changes nothing
    if not gate:
        return "", False
    if flags.get("no_verify"):
        return "skipped (--no-verify)", False
    if flags.get("untrusted"):
        return "skipped (not approved yet: ak trust)", False
    why = D.is_unsafe(gate) or D.is_unsafe(setup)
    if why:
        return f"skipped (unsafe: {why})", False
    done = gate_check(root, gate)
    if done.get("status") in ("pass", "running") and done.get("setup", setup) == setup:
        return "", False                        # passed (or is being checked) already; doctor shows it
    return "", True


def run_init(root: Path, *, interactive: bool, flags: dict | None = None, inp: Callable[[str], str] = input,
             out: Callable[[str], Any] = print, machine: dict | None = None, verify=None, home: Path | None = None) -> int:
    """`verify`, when given (tests), runs the gate check inline instead of in a detached process."""
    flags = dict(flags or {})
    say = out
    asker = Asker(interactive and not flags.get("yes"), inp, say)
    top = util.git_toplevel(root)
    if not top:
        say(f"ak init: {root} is not a git repository. {GIT_FIRST}.")
        return 2
    root = Path(top)
    if util.run(["git", "-C", str(root), "rev-parse", "--verify", "-q", "HEAD"]).returncode != 0:
        say(f"ak init: {root} has no commits yet. {GIT_FIRST}.")
        return 2

    path = util.config_path(root)
    old_text = path.read_text() if path.is_file() else ""
    try:
        existing = C.parse_file(path) if old_text else {}
    except C.ConfigError as e:
        say(f"ak init: {e}\n{C.CONFIG_FIX}")
        return 2
    shared, shared_rules, swarn = TF.load(root)
    flags["shared"] = shared
    from . import trust
    # commands someone else wrote: a committed config, or the team's AGENTRYKIT.md
    cloned = bool(trust.untrusted(root, existing)) if existing else bool(shared) and bool(trust.untrusted(root, shared))
    pwarn: list[str] = list(swarn)
    profile = P.load(pwarn)
    had_profile = P.path().is_file()
    flags["has_state"] = util.state_dir(root, create=False).is_dir()
    det = D.detect_all(root, profile, home=home, machine=machine)

    plan = plan_init(root, flags, profile, det, existing)
    if plan.member:
        return _member(root, plan, say, flags)
    if asker.interactive and not old_text and not flags.get("print"):
        say(WELCOME + "\n")
    if plan.questions and asker.interactive and not flags.get("ask_all"):
        flags["answers"] = ask_questions(plan, asker)
        plan = plan_init(root, flags, profile, det, existing)
    tree = plan.tree
    if flags.get("ask_all") and asker.interactive:
        tree = ask_all(root, tree, asker)
        plan.errors, plan.warnings = C.validate(tree)
    for w in pwarn + plan.warnings:
        say(f"warning: {w}")
    if plan.errors:
        for e in plan.errors:
            say(f"error: {e}")
        return 2

    if flags.get("print"):
        say(C.dumps(tree).rstrip())
        for line in plan.lines:
            say(line)
        return 0

    if cloned and not trust.ensure(root, tree, interactive=asker.interactive, inp=inp, out=say):
        flags["untrusted"] = True
    gv, start_check = _gate_plan(root, tree, existing, flags)
    C._set_in(tree, "commands.gate_verified", gv)
    new_text = C.dumps(tree)

    lines = list(plan.lines)
    if shared and not existing:
        lines.append(f"  team      prefilled from {TF.NAME}")
    elif shared and TF.differs(shared, tree):
        keys = TF.differs(shared, tree)
        lines.append(f"  team      {TF.NAME} differs on {', '.join(keys[:4])}{' …' if len(keys) > 4 else ''}: your "
                     "config wins here (`ak config set` to take the team's, `ak share` to update the file)")
    if new_text != old_text:
        C.save(root, tree)
    from agentrykit import owner
    if not flags.get("untrusted") and not owner.in_chat():
        trust.approve(root, tree)      # written or confirmed by the person running init here (never a chat)
    written = install_extras(root, tree, say, shared_rules)
    add_exclude(root)
    sd = util.state_dir(root)
    if start_check:
        if verify is not None:
            gv = gate_check_text(run_gate_check(root, tree, verify))
        else:
            start_gate_check(root)
            gv = "checking in the background (`ak doctor` shows the result; the first merge runs it too)"
    elif not gv and C._get_in(tree, "commands.gate", ""):
        gv = gate_check_text(gate_check(root, C._get_in(tree, "commands.gate", "")))
    if gv:
        lines.append(f"  gate check {gv}")
        if gv.startswith(("fail", "timeout")):
            lines += _gate_cause(root, gv, C._get_in(tree, "commands.gate", ""))
    try:
        from . import registry as R
        if R.ensure(root)[1]:
            lines.append(f"Registered in the machine registry ({R.path()}); see `ak projects list`")
    except Exception as e:   # noqa: BLE001  joining must never fail init
        lines.append(f"warning: not registered ({e}); run `ak projects add .`")
    if not had_profile:
        P.save(P.from_tree(tree))
        lines.append(f"Saved your preferences to {P.path()} (every later `ak init` reuses them)")
    elif flags.get("save_roles") and (profile.get("roles") or {}).get("enabled") != list(tree["roles"]):
        P.set_key("roles.enabled", ",".join(tree["roles"]))
        lines.append("Saved these roles as your default for the next project")
    changed = new_text != old_text or bool(written)
    if not changed:
        lines.append("ak init: no changes")
    elif old_text:
        diff = [x.rstrip("\n") for x in difflib.unified_diff(old_text.splitlines(True), new_text.splitlines(True),
                                                             "config.toml", "config.toml", n=0)
                if not x.startswith(("---", "+++", "@@"))]
        lines.append("Changed in .agentrykit/config.toml:" if diff else "Updated role files / guard")
        lines += [f"  {x}" for x in diff[:8]] + (["  ..."] if len(diff) > 8 else [])
    lines += _local_lines(root, shared)
    sample_role = next((r for r in ("developer", "qa", "reviewer") if r in tree["roles"]), None)
    if not old_text and sample_role and asker.interactive and asker.yes_no(Q_SAMPLE, False):
        from . import board as B
        t = B.Board(sd).add(sample_role, SAMPLE[0], scope=SAMPLE[1])
        lines.append(f"Added {t['id']} ({SAMPLE[0]}): `ak up` starts a chat on it")
    lines.append(f"State (outside the repo): {sd}")
    lines.append("Change anything: `ak config set <key> <value>` (this project), `ak profile set …` (you)")
    lines += _next_steps(tree, det)
    if len(lines) > MAX_LINES:
        lines = lines[:MAX_LINES - 1] + ["  (more: `ak config show`)"]
    for line in lines:
        say(line)
    return 0


def _local_lines(root: Path, shared: dict) -> list[str]:
    """Where the kit's files live, in one or two lines."""
    if kit_tracked(root):
        return [f"note: {util.KIT_DIR}/ is committed in this repo (from before it went local); it keeps working. "
                f"`ak doctor --fix` moves it out of git (the files stay on disk)"]
    out = [f"Local only: {util.KIT_DIR}/ is in .git/info/exclude, so git status stays clean"]
    if not shared:
        out.append(f"Share with your team: `ak share` writes {TF.NAME} (commit that one file)")
    return out


def _gate_cause(root: Path, gv: str, gate: str) -> list[str]:
    """The top error in the gate's log and the command that fixes it, so nobody has to open the log."""
    log = Path(gv[gv.find("(log ") + 5:].rstrip(")")) if "(log " in gv else None
    try:
        text = log.read_text(errors="replace") if log else ""
    except OSError:
        return []
    cause, fix = D.gate_failure_cause(text[-200_000:], root, gate)
    return ([f"  cause: {cause[:300]}"] if cause else []) + ([f"  fix: {fix}"] if fix else [])


def _next_steps(tree: dict, det: D.Detection) -> list[str]:
    out = ["Next:"]
    if not det.value("tools.tmux"):
        out.append("  install tmux (the cockpit needs it)")
    if not det.value("tools.claude"):
        out.append("  install Claude Code (`claude` not found on PATH)")
    if C._get_in(tree, "project.user_type", "") == "owner":
        out.append("  ak up                       then talk only to the assistant chat")
    else:
        out.append("  ak add \"<what to build>\"     a first ticket")
        out.append("  ak up                       start the team")
    return out


def _member(root: Path, plan: InitPlan, say, flags: dict) -> int:
    errors, _ = C.validate(plan.tree)
    for e in errors:
        say(f"error: {e}")
    if errors:
        return 2
    if flags.get("print"):
        for line in plan.lines:
            say(line)
        return 0
    try:
        from . import guard
        guard.install(root)
    except Exception as e:   # noqa: BLE001
        say(f"warning: guard not installed: {e} (run `ak guard install`)")
    add_exclude(root)
    sd = util.state_dir(root)
    for line in plan.lines + _local_lines(root, {"member": True}) + [f"State (outside the repo): {sd}", "Next: ak up"]:
        say(line)
    return 0


# ---------- CLI ----------

def _cmd_check_gate(root: Path) -> int:
    """The detached background check `ak init` starts (hidden flag). Runs only approved, safe commands."""
    from . import trust
    path = util.config_path(root)
    if not path.is_file():
        return 2
    tree = C.parse_file(path)
    gate = C._get_in(tree, "commands.gate", "")
    setup = C._get_in(tree, "commands.worktree_setup", "")
    if not gate or D.is_unsafe(gate) or D.is_unsafe(setup) \
            or not trust.allowed(root, tree, "commands.gate") or not trust.allowed(root, tree, "commands.worktree_setup"):
        return 2
    if gate_check(root, gate).get("status") == "running":
        return 0                                   # one already runs
    return 0 if run_gate_check(root, tree)["status"] == "pass" else 1


def cmd_init(a) -> int:
    start = Path(a.dir).resolve() if a.dir else Path.cwd()
    top = util.git_toplevel(start)
    if not top:
        print(f"ak init: {start} is not inside a git repository. {GIT_FIRST}.", file=sys.stderr)
        return 2
    try:
        sets = parse_sets(a.set)
        if a.user_type:
            C._set_in(sets, "project.user_type", a.user_type)
        if a.name:
            C._set_in(sets, "project.name", a.name)
        if a.stack:
            C._set_in(sets, "project.stack", a.stack)
        if a.roles:
            sets["roles"] = _split(a.roles)
        if a.check_gate:
            return _cmd_check_gate(Path(top))
        flags = {"save_roles": bool(a.roles), "set": sets, "from": load_answers(a.answers) if a.answers else {}, "yes": a.yes,
                 "ask_all": a.ask_all, "no_verify": a.no_verify, "print": a.print}
        return run_init(Path(top), interactive=sys.stdin.isatty() and not a.yes, flags=flags)
    except C.ConfigError as e:
        print(f"ak init: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nak init: stopped", file=sys.stderr)
        return 130


def register(sub) -> None:
    p = sub.add_parser("init", help="set this repo up in seconds (asks at most two questions; --yes asks none)",
                       description="Detects the stack, commands, gate and machine, reuses your profile and the team's "
                                   "AGENTRYKIT.md if there is one, and writes .agentrykit/ (local: kept out of git, "
                                   "never committed). The gate is checked in the background (`ak doctor`). Safe to re-run.")
    p.add_argument("--yes", "-y", action="store_true", help="take every default, ask nothing")
    p.add_argument("--ask-all", action="store_true", help="walk every setting (the long wizard)")
    p.add_argument("--from", dest="answers", metavar="answers.toml",
                   help="pre-answers: a partial config.toml; may also hold roles = [\"lead\", ...]")
    p.add_argument("--set", action="append", default=[], metavar="key=value",
                   help="pre-answer one key (repeatable), e.g. --set commands.gate='make check'")
    p.add_argument("--user-type", choices=C.USER_TYPES)
    p.add_argument("--name", help="project name")
    p.add_argument("--stack", choices=C.STACKS)
    p.add_argument("--roles", help="comma list, e.g. lead,developer,reviewer,qa (skips the roles question; "
                                   "saved as your default)")
    p.add_argument("--dir", help="project directory (default: here)")
    p.add_argument("--no-verify", action="store_true", help="do not start the background gate check")
    p.add_argument("--no-commit", action="store_true", help=argparse.SUPPRESS)   # init never commits now
    p.add_argument("--check-gate", action="store_true", help=argparse.SUPPRESS)  # the background check itself
    p.add_argument("--print", action="store_true", help="print the config it would write; write nothing")
    p.add_argument("--dry-run", dest="print", action="store_true", help=argparse.SUPPRESS)
    p.set_defaults(func=cmd_init)
