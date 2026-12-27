"""`ak doctor`: is this machine + project ready, and is a worker's start lean enough?

Checks: config valid; git, tmux, Python, Claude Code (and the launch flags the kit needs); the repo,
its main branch and `git worktree`; tmux kills in the repo that name no socket of their own; the state dir; the Claude login; the guard hook; commands; role and
rules sizes (and learned notes, project CLAUDE.md); caps against this machine; secrets in .agentrykit/;
the machine registry and, when Home is in use, its ticker, web page, allot.json age and web token mode;
and the estimated first-call context of every worker role against `budget.start_tokens_max` /
`budget.after_brief_tokens_max`. `--probe` runs the real worker command once, headless on haiku,
and saves the measured floor in `<state>/probe.json`, which later estimates use. Exit 1 when anything FAILs.
Owner: A.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable

from agentrykit import procfs
from . import config as C
from . import term
from . import util

NEEDS_GIT = (2, 38)
NEEDS_TMUX = (3, 2)
NEEDS_PY = (3, 11)
CLAUDE_FLAGS = ("--agent", "--effort", "--autocompact", "--strict-mcp-config", "--mcp-config",
                "--setting-sources", "--disable-slash-commands")

# Estimates (tokens) for what the floor does not include; see docs/TOKENS.md.
AMBIENT_MCP = 10000      # claude.ai connectors, browser tools and their instructions when MCP is not strict
PER_MCP_SERVER = 600     # one named MCP server's tool list
SKILLS_LIST = 4200       # the skills list when slash commands stay on (the default, launch.slash_commands)
GIT_STATUS = 500         # the git status block of an interactive start
TICKET_PACKET = 6 * 1024 // 4   # a 6 KB ticket packet (`ak board show T-n`) read at step 1
RULE_BY_NUMBER = 150     # one numbered rule
CLAUDE_MD_MAX = 4000     # project CLAUDE.md, tokens
NEAR = 0.9               # warn within 10% of a cap
PROBE_FILE = "probe.json"

# Email addresses and strings that look like keys; never allowed in .agentrykit/ (it is committed).
EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}\b")
EMAIL_OK = re.compile(r"@(?:[a-z0-9-]+\.)*(?:example\.(?:com|org|net)|example|invalid|test|localhost)$", re.I)
KEY_RES = (
    re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}"),       # Anthropic / OpenAI
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),                         # AWS access key id
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}"),                  # GitHub tokens
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),                # Slack
    re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),                     # Google API key
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
)

Runner = Callable[..., "util.subprocess.CompletedProcess"]


@dataclass
class Check:
    status: str        # ok | warn | fail
    name: str
    detail: str
    fix: str = ""
    fixable: bool = False      # `ak doctor --fix` can apply the fix itself


def _ver(text: str) -> tuple[int, ...]:
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", text or "")
    return tuple(int(x) for x in m.groups() if x is not None) if m else ()


def _fmt_ver(v: tuple[int, ...]) -> str:
    return ".".join(map(str, v))


class Doctor:
    def __init__(self, root: Path, cfg: C.Config | None, *, machine: tuple[int, float] | None = None,
                 runner: Runner | None = None):
        self.root = root
        self.cfg = cfg
        self.machine = machine          # (cores, ram_gb); None = this machine
        self.runner = runner
        self.checks: list[Check] = []
        self.fixers: dict[int, Callable[[], str]] = {}      # check index -> what `--fix` runs (returns one line)
        self.login: Callable[[str], tuple[str, str]] | None = None   # login.status; None = not checked
        self.budget_rows: list[dict] = []

    def add(self, status: str, name: str, detail: str, fix: str = "", fixer: Callable[[], str] | None = None) -> None:
        self.checks.append(Check(status, name, detail, fix, fixer is not None))
        if fixer is not None:
            self.fixers[len(self.checks) - 1] = fixer

    # ---- tools ----
    def check_tools(self) -> None:
        from agentrykit import selfupdate
        about = selfupdate.describe()
        self.add("ok", "agentrykit", f"{about}; config format v{C.CONFIG_VERSION}",
                 "" if "not a git checkout" in about else "`ak self-update --check` says whether an update is waiting")
        py = sys.version_info[:2]
        self.add("ok" if py >= NEEDS_PY else "fail", "python", _fmt_ver(py),
                 "" if py >= NEEDS_PY else f"install Python >= {_fmt_ver(NEEDS_PY)}")
        missing_tools: set[str] = set()
        for name, need, cmd, fix in (
            ("git", NEEDS_GIT, ["git", "--version"], "install or upgrade git"),
            ("tmux", NEEDS_TMUX, ["tmux", "-V"], "install tmux (apt install tmux / brew install tmux)"),
        ):
            r = util.run(cmd)
            if r.returncode != 0:
                self.add("fail", name, "not found", fix)
                missing_tools.add(name)
                continue
            v = _ver(r.stdout)
            ok = v >= need
            self.add("ok" if ok else "fail", name, _fmt_ver(v) or r.stdout.strip(),
                     "" if ok else f"needs >= {_fmt_ver(need)}: {fix}")
        from agentrykit import launch as L
        sock = L.socket_problem()
        if "tmux" in missing_tools:
            pass                        # no tmux, no socket to be fine
        elif sock:
            self.add("fail", "tmux socket", sock.split("; ")[0],
                     "set a shorter TMUX_TMPDIR, e.g. export TMUX_TMPDIR=$HOME/.cache/tm")
        else:
            self.add("ok", "tmux socket", f"{len(L.socket_path().encode())} bytes")
        if L.locale_is_utf8():
            self.add("ok", "locale", "UTF-8")
        else:
            lc = next((f"{k}={os.environ[k]}" for k in ("LC_ALL", "LC_CTYPE", "LANG") if os.environ.get(k)), "unset")
            self.add("warn", "locale", f"{lc} is not UTF-8; the kit sets {next(iter(L.utf8_env().values()))} in its panes",
                     "other tmux sessions show symbols as '_': add `export LC_CTYPE=C.UTF-8` to your shell profile")
        claude = util.which("claude")
        if not claude:
            self.add("fail", "claude", "Claude Code not on PATH", "install Claude Code and sign in")
            return
        v = util.run(["claude", "--version"], timeout=30)
        self.add("ok", "claude", (v.stdout.strip() or claude))
        h = util.run(["claude", "--help"], timeout=30)
        missing = [f for f in CLAUDE_FLAGS if f not in (h.stdout + h.stderr)]
        if missing:
            self.add("fail", "claude flags", "missing " + " ".join(missing), "upgrade Claude Code (`claude update`)")
        else:
            self.add("ok", "claude flags", "all launch flags present")

    # ---- repo ----
    def check_repo(self) -> None:
        top = util.git_toplevel(self.root)
        if not top:
            self.add("fail", "git repo", f"{self.root} is not a git repository", "git init")
            return
        from agentrykit import ownerstate
        main = ownerstate.trunk(self.root)  # the main checkout's config, even from a ticket worktree
        r = util.run(["git", "-C", str(self.root), "rev-parse", "--verify", "-q", f"refs/heads/{main}"])
        if r.returncode != 0:
            self.add("fail", "main branch", f"branch {main!r} not found",
                     f"create it or `ak config set project.main_branch <name>`")
        else:
            rec, cur = ownerstate.recorded_main(self.root), r.stdout.strip()
            was = ownerstate.recorded_branch(self.root)
            if was and was != main:         # never compare a sha across branches
                self.add("warn", "main branch",
                         f"the trunk changed from {was} to {main}; ak merge refuses until {main} is accepted",
                         f"check `git log {main}`, then `ak merge --accept-main --reason \"<why>\"`")
            elif rec and rec != cur:        # someone committed on main by hand
                self.add("fail", "main branch",
                         f"{main} moved outside the gate ({rec[:9]} -> {cur[:9]}); ak merge refuses until it is "
                         "accepted",
                         f"check `git log {rec[:9]}..{main}`, then `ak merge --accept-main --reason \"<why>\"`")
            else:
                self.add("ok", "main branch", main)
        if self.cfg:
            from agentrykit import ownerstate
            loose = ownerstate.unconfirmed(self.root, self.cfg.get("approvals", {}) or {})
            if loose:                       # the repo file alone never loosens the guard
                self.add("warn", "approvals",
                         f"{', '.join('approvals.' + k for k in loose)} = false in the repo config only; the guard "
                         "still asks, because the owner has not set it on this machine",
                         " ; ".join(f"ak config set approvals.{k} false" for k in loose) + " (in your own terminal)")
        from . import init_wizard as W
        if W.kit_tracked(self.root):        # set up before the kit's folder went local
            self.add("warn", "kit folder", f"{util.KIT_DIR}/ is committed to git; it works, but it is meant to stay "
                     "on each laptop (the team shares AGENTRYKIT.md instead)",
                     f"git rm -r --cached {util.KIT_DIR} (files stay on disk), then `ak share` and commit",
                     lambda: W.untrack_kit(self.root))
        wt = util.run(["git", "-C", str(self.root), "worktree", "list", "--porcelain"])
        if wt.returncode != 0:
            self.add("fail", "git worktree", wt.stderr.strip()[:200], "upgrade git")
        else:
            n = wt.stdout.count("worktree ")
            self.add("ok", "git worktree", f"{n} worktree(s)")
        bad = scan_tmux_kills(self.root)
        if bad:
            self.add("warn", "tmux kills", f"{len(bad)} tmux kill without its own socket ({', '.join(bad[:4])}"
                     f"{', …' if len(bad) > 4 else ''}): run from a cockpit pane it hits the person's tmux server",
                     "name a private server: env -u TMUX tmux -L <name> kill-server (or -S <path>); "
                     "a line that truly means it ends with `ak: tmux-kill-ok`")

    # ---- config ----
    def check_config(self) -> bool:
        path = util.config_path(self.root)
        if not path.is_file():
            self.add("fail", "config", f"{path} not found", "ak init")
            return False
        errors, warnings = C.validate(self.cfg)
        for w in warnings:
            self.add("warn", "config", w)
        for e in errors:
            self.add("fail", "config", e, f"ak config set ... (or edit {path})")
        if not errors:
            self.add("ok", "config", f"valid ({len(self.cfg.roles())} roles)")
        return not errors

    def check_top_role(self) -> None:
        """A solo lead becomes the project's Assistant; say so once, after it happens."""
        from . import roles as R
        try:
            R.migrate_top_role(self.root)
        except Exception as e:  # noqa: BLE001 - a failed move must not hide the other checks
            self.add("warn", "top chat", f"could not finish the lead -> assistant move: {e}", "ak doctor (retry)")
            return
        note = R.pop_migration_note(self.root)
        if note:
            self.add("ok", "top chat", note)

    def check_state(self) -> None:
        try:
            sd = self.cfg.state_dir
            probe = sd / ".doctor-write-test"
            util.atomic_write(probe, "ok")
            probe.unlink()
            self.add("ok", "state dir", str(sd))
        except OSError as e:
            self.add("fail", "state dir", str(e), "check the permissions of the state dir (`ak config path --state`; AGENTRYKIT_STATE_DIR overrides it)")
            return
        bad = []
        board = sd / "board"
        for f in sorted(board.glob("T-*.json")) if board.is_dir() else []:
            try:
                json.loads(f.read_text())
            except (OSError, ValueError):
                bad.append(f.name)
        if bad:
            self.add("fail", "board", f"unreadable ticket file(s): {', '.join(bad[:5])}",
                     f"fix or move them out of {board}")

    def check_restarts(self) -> None:
        """Queued tickets whose chat died or failed to start: a restart loop, said out loud."""
        from agentrykit import board as B, dispatch as D
        try:
            rows = [(t["id"], D.restarts(t)[0]) for t in B.board_for(self.root).queued()]
        except Exception:  # noqa: BLE001 - check_state reports an unreadable board
            return
        rows = [(i, n) for i, n in rows if n >= D.LOOPING_FROM]
        if rows:
            most = D.max_restarts(self.cfg.data)
            again = rows

            def stop() -> str:
                board = B.board_for(self.root)
                for i, n in again:
                    board.update(i, status="blocked", by="doctor",
                                 note=f"stopped by doctor: its chat died or failed to start {n} times in a row; "
                                      f"fix the cause, then `ak board requeue {i}`")
                return f"blocked {', '.join(i for i, _ in again)} (they start again after `ak board requeue T-n`)"
            self.add("warn", "looping", ", ".join(f"{i} ({n} of {most})" for i, n in rows[:8])
                     + ": the chat died or failed to start; it is blocked at the last try",
                     "ak status (the reason is on the ticket: `ak board show T-n`)", stop if again else None)

    def check_claude_login(self) -> None:
        from agentrykit import logins
        for level, what, text, fix in logins.doctor(self.cfg.tree()):
            self.add(level, what, text, *([fix] if fix else []))

    def cockpit_cfg(self) -> dict:
        """The config the way the cockpit itself builds it (project.root set), so `launch` finds the same
        keyed tmux session the cockpit runs in. `Config.tree()` has no project.root and fell back to the
        legacy name."""
        from . import board as B
        return B.kit_config(self.root)

    def check_watcher(self) -> None:
        """The watcher is the only thing that reaches the top chat; it must run whenever the cockpit is up."""
        try:
            from . import launch as L
            from . import watcher as Wt
        except ImportError:
            return
        tree = self.cockpit_cfg()
        if not L.has_session(tree):
            self.add("ok", "watcher", "cockpit is down (the watcher starts with `ak up`)")
            return
        pid = Wt.running_pid(self.root)
        if pid:
            self.add("ok", "watcher", f"running (pid {pid}) while the cockpit is up")
        else:
            self.add("fail", "watcher", "not running while the cockpit is up: the top chat gets no board/review messages",
                     "ak up (starts it) or ak watch start", lambda: Wt.start(self.root))

    def check_gate_nice(self) -> None:
        """A running gate below its configured priority: a process under it reniced itself above
        limits.gate_nice (a project's gate script running `renice 19` made every gate ~16x slower)."""
        from . import slots
        for o in slots.gate_nice_over(self.root, self.cfg.raw):
            self.add("warn", "gate nice", slots.nice_over_line(o),
                     "remove the renice/nice from the gate command or its script (the kit sets the gate's nice)")

    def check_connectors(self) -> None:
        """The account's claude.ai connectors reach every role's chats unless roles.<r>.connectors = false; each running chat's line names the connectors it actually loaded."""
        try:
            from . import board as B
            from . import connectors as K
            from . import launch as L
        except ImportError:
            return
        tree = self.cockpit_cfg()
        off = [n for n in self.cfg.roles() if not L.connectors_on(tree, n)]
        self.add("ok", "connectors", "on for every role" if not off else f"off for {', '.join(off)} "
                 "(roles.<r>.connectors); sending through them needs the owner (approvals.messages)")
        try:
            rows = K.report(tree, B.kit_state_dir(self.root))
        except Exception:  # noqa: BLE001 - no tmux or an unreadable transcript: nothing to show
            rows = []
        for label, found in rows:
            role = label.split(" · ")[0].lower()
            warn = found == [] and L.connectors_on(tree, role)
            self.add("warn" if warn else "ok", f"connectors {label}", K.describe(found),
                     "sign the account in to claude.ai connectors (claude.ai/settings/connectors)" if warn else "")

    def check_stuck(self) -> None:
        """Tickets in progress whose chat is gone (a reboot, a closed terminal): nothing works on them until
        dispatch runs again."""
        try:
            from . import board as B
            from . import launch as L
            from . import dispatch as DP
            from .util import boot_id
            live, boot = L.live_panes(self.cockpit_cfg()), boot_id()
            rows = [t for t in B.Board(self.cfg.state_dir).all() if t["status"] == "in-progress"
                    and (DP.lost_in_reboot(t, boot) or ((t.get("claim") or {}).get("pane")
                                                         and t["claim"]["pane"] not in (live or set())))]
        except Exception:   # noqa: BLE001  a broken board is reported by check_state
            return
        if not rows:
            return
        stuck, n = [t["id"] for t in rows], len(rows)

        def requeue() -> str:
            # Asked again here, not trusted from the check: a chat that is alive now is never requeued.
            cfg = self.cockpit_cfg()
            alive = L.live_panes(cfg) or set()
            gone = [t for t in rows if DP.lost_in_reboot(t, boot) or (t.get("claim") or {}).get("pane") not in alive]
            acts = [DP.Action("requeue", t["id"], t["role"],
                              reason=(f"{DP.REBOOT}: its chat ({t.get('owner')})" if DP.lost_in_reboot(t, boot)
                                      else f"its chat ({t.get('owner')}) is gone")) for t in gone]
            DP.execute(self.root, cfg, self.cfg.state_dir, acts, log=lambda s: None)
            kept = len(rows) - len(gone)
            return (f"{len(gone)} back in the queue (or in review when already merged); `ak up` starts their chats"
                    + (f"; {kept} left alone, their chat is alive" if kept else ""))
        self.add("fail", "stuck tickets", f"{n} in progress with no chat: {', '.join(stuck[:6])}{' ...' if n > 6 else ''}",
                 "ak up (puts them back in the queue and starts their chats)", requeue)

    def check_identity(self) -> None:
        """The name board notes record for this person (and for their chats, as `for`)."""
        from . import board as B
        if B._git_user(str(self.root)):
            self.add("ok", "identity", f"board notes say {B.human()!r} (git user.name)")
        else:
            self.add("warn", "identity", f"no git user.name: board notes say the login {B.human()!r}, "
                     "which teammates may not recognise", "git config user.name '<your name>'")

    def check_worktrees(self) -> None:
        """Worktrees nothing needs any more (merged, clean, idle) or whose folder is gone."""
        try:
            from . import worktree as WT
            left = [p for p, what in WT.prune(self.root, dry_run=True) if what.startswith(("would remove", "pruned"))]
        except Exception:   # noqa: BLE001  not a git repo: check_repo says so
            return
        if left:
            self.add("warn", "worktrees", f"{len(left)} leftover (merged or missing): {', '.join(Path(p).name for p in left[:6])}",
                     "ak wt prune", lambda: f"removed {sum(w == 'removed' or w.startswith('pruned') for _, w in WT.prune(self.root))}")

    def check_login(self) -> None:
        """A signed-out login kills every chat started on it."""
        if self.login is None:
            return
        from . import login as LG
        from . import account as A
        mine = A.configured(self.cfg.tree())
        for d in [d for d in mine if Path(os.path.expanduser(d)).is_dir()] if mine else [""]:
            state, detail = self.login(d)
            who = d or "current Claude login"
            if state == "in":
                self.add("ok", "login", f"{who}: {detail}")
            else:
                self.add("fail" if state == "out" else "warn", "login", f"{who}: {detail}", LG.how(d))

    def check_strict(self, host=None) -> None:
        """Strict tier: only once `ak strict setup` has run here. The setup is complete,
        repo and state are on a filesystem that keeps Unix modes (not drvfs), and the kernel switches."""
        if not (sys.platform.startswith("linux") or sys.platform == "darwin"):
            return
        from . import strict_setup as S
        host = host or S.Host()
        mac = S._system(host) == "darwin"
        if not S.installed(host):
            return
        import pwd
        owner = pwd.getpwuid(os.getuid())[0]
        try:
            left = S.plan(owner, S.default_claude_dirs(), host, home=str(Path.home()))
        except S.SetupError as e:
            self.add("fail", "strict setup", str(e), "see SAFETY.md (strict tier)")
        else:
            if left:
                self.add("warn", "strict setup", f"{len(left)} step(s) not done: {left[0].what}", "ak strict setup")
            else:
                self.add("ok", "strict setup", f"{S.AGENT}, {S.GATE}, {S.GROUP}, sudoers, {S.STATE_BASE}/{owner}")
        from . import akd
        if akd.wanted():                           # akd answers, and as the owner
            status, detail, fix = akd.health()
            self.add(status, "akd", detail, fix)
        for d in S.default_claude_dirs():           # the shared config dirs, read and refresh only
            probs = S.shared_dir_problems(d, os.getuid(), host)
            if probs:
                path, why, fix = probs[0]
                more = f" (+{len(probs) - 1} more)" if len(probs) > 1 else ""
                self.add("fail", "shared dir", f"{path}: {why}{more}", fix)
            else:
                self.add("ok", "shared dir", f"{d} shared with {S.GROUP}; what makes Claude run something is yours only")
        if mac:                                    # no /proc/mounts or Linux sysctls to read on a Mac
            return
        for what, path in (("repo", self.root), ("state", util.state_dir(self.root, create=False))):
            kind = S.no_modes(host, str(path))
            if kind:
                self.add("fail", "strict fs", f"{what} {path} is on {kind}, which ignores Unix permissions",
                         "move it under /home (in WSL2 keep it out of /mnt/c)")
        for status, name, detail, fix in S.kernel_notes(host):
            self.add(status, name, detail, fix)

    def check_trust(self) -> None:
        from . import trust
        new = trust.untrusted(self.root, self.cfg)
        if new:
            self.add("fail", "trust", f"{', '.join(sorted(new))} from this repo's config not approved on this machine: "
                     "nothing runs them until you do", "ak trust (shows each command, then asks)")

    def check_registry(self) -> None:
        from . import projects as PJ
        from . import registry as R
        try:
            was = PJ.moved_from(self.root)
            if was is not None:
                self.add("fail", "moved", f"this folder used to be {was.root}; its board and state are still "
                         "filed under the old place, so the board here looks empty", "ak projects relink")
                return
            if R.is_registered(self.root):
                self.add("ok", "registry", "registered in the machine registry")
                me = next((p for p in R.load() if p.key == util.project_id(R._main_root(self.root))), None)
                if me is not None and R.missing_parent(me):
                    self.add("warn", "parent", f"its parent project '{me.parent}' is no longer registered; "
                             "the page shows it at top level", f"ak projects set {me.key} --parent none")
            else:
                self.add("warn", "registry", "not in the machine registry", "ak projects add .")
        except R.RegistryError as e:
            self.add("warn", "registry", str(e))

    def check_home(self) -> None:
        """While Home is open its ticker and web page run; allot.json is fresh; web.json is 0600.

        Reads the files under _home/ directly (pid files, allot.json, web.json) so it needs none of the Home modules."""
        home = _home_dir()
        if not home.is_dir():
            return
        up = _home_session_up()
        for name, pid, fix in (("home ticker", _pid_in(home / "pid"), "ak home tick start"),
                               ("home web", _web_pid(home / "web.json"), "ak home web")):
            if pid:
                self.add("ok", name, f"running (pid {pid})")
            elif up:
                self.add("warn", name, "not running while Home is open", fix)
        allot = home / "allot.json"
        if allot.is_file():
            age = _allot_age_min(allot)
            if age is None or age >= ALLOT_STALE_MIN:
                what = "unreadable" if age is None else f"{age:.0f} min old"
                self.add("warn" if up else "ok", "allot.json",
                         f"{what}: dispatch ignores it and uses limits.max_chats",
                         "ak home tick status (the ticker rewrites it every tick)" if up else "")
            else:
                self.add("ok", "allot.json", f"fresh ({age:.0f} min old)")
        web = home / "web.json"
        if web.is_file():
            mode = web.stat().st_mode & 0o777
            if mode & 0o077:
                self.add("fail", "web token", f"{web} is mode {mode:o}: other users can read the token and approve tickets",
                         f"chmod 600 {web}")
            else:
                self.add("ok", "web token", "web.json is private (0600)")

    def check_shims(self) -> None:
        """A <state>/bin/ak that runs a linked worktree's code makes every chat run an unmerged branch."""
        from . import launch as L
        for state in (self.cfg.state_dir, _home_dir()):
            ak = state / "bin" / "ak"
            kit = L.shim_pythonpath(ak) if ak.is_file() else None
            main = L.worktree_main(kit) if kit else None
            if main:
                self.add("fail", "ak shim", f"{ak} runs the worktree {kit}, not the main checkout {main}",
                         "rewrite it from the main checkout", lambda st=state: f"rewrote {L.ensure_shim(st) / 'ak'}")

    def check_guard(self) -> None:
        mode = self.cfg.get("launch.permission_mode")
        try:
            from . import guard as G   # owned by C
        except ImportError:
            G = None
        installed = bool(G.installed(self.root)) if G and hasattr(G, "installed") else _guard_in_settings(self.root)
        problem = _guard_self_test(G, self.root) if (installed and G) else None
        if installed and not problem:
            self.add("ok", "guard", "PreToolUse guard hook installed and blocking")
        elif mode == "bypass-with-guard":
            self.add("fail", "guard", problem or "launch.permission_mode is bypass-with-guard but no guard hook is installed",
                     "ak guard install, or `ak config set launch.permission_mode acceptEdits`")
        else:
            self.add("warn", "guard", problem or "no guard hook (chats will ask before risky commands)", "ak guard install")
        self.check_sandbox()

    def check_sandbox(self) -> None:
        """Names the project's same-user tier: contained (Claude Code's sandbox on) or guard only."""
        from agentrykit import contained
        m = self.cfg.get("launch.sandbox") or "auto"
        why = contained.unavailable() if m != "off" else None
        if m == "off":
            self.add("warn", "sandbox", "guard only: launch.sandbox is off, chats' commands run unconfined as you",
                     "`ak config set launch.sandbox auto`")
        elif why and m == "worktree":
            self.add("fail", "sandbox", f"launch.sandbox is worktree but the sandbox cannot run ({why}): "
                     "every chat would refuse to start", "install bubblewrap and socat and allow user namespaces, "
                     "or `ak config set launch.sandbox auto`")
        elif why:
            self.add("warn", "sandbox", f"guard only: the OS sandbox cannot run here ({why})",
                     "install bubblewrap and socat and allow unprivileged user namespaces (docs/SAFETY.md)")
        else:
            self.add("ok", "sandbox", "contained: chats' commands cannot read your keys or credentials and write "
                     "only to their worktree, their branch and the kit's state")

    def check_commands(self) -> None:
        for key in ("gate", "worktree_setup", "test", "lint", "release", "deploy"):
            cmd = self.cfg.get(f"commands.{key}")
            if not cmd:
                if key == "gate":
                    self.add("warn", "gate", "commands.gate is empty: merges land untested",
                             "ak config set commands.gate '<your test command>'")
                continue
            exe = _first_exe(cmd)
            if exe and not _exe_found(exe, self.root):
                self.add("warn", f"commands.{key}", f"{exe!r} not found on PATH", f"install it or fix commands.{key}")
            elif key == "gate":
                gv = self._gate_verified()
                if gv.startswith(("fail", "timeout", "skipped", "stopped")):
                    from . import init_wizard as W
                    why = " ".join(x.strip() for x in W._gate_cause(self.root, gv, cmd))
                    self.add("warn", "gate", f"{cmd}  (last check: {gv})" + (f"; {why}" if why else ""),
                             "run `ak init` again (without --no-verify) to check it" if gv.startswith("skipped")
                             else "fix the gate, then `ak init` again to re-check it (in the background)")
                else:
                    self.add("ok", "gate", f"{cmd}  ({gv})" if gv else f"{cmd}  (not checked yet: the first merge runs it)")

        from . import merge
        form = merge.gate_pytest_form(self.cfg.data)
        for key in ("gate_rerun", "targeted_test"):     # a bare `pytest` imports the installed package
            cmd = self.cfg.get(f"commands.{key}") or ""
            if form and merge.bare_pytest(cmd):
                self.add("warn", f"commands.{key}", f"the gate runs `{form}` (the tree first on sys.path) but "
                         f"commands.{key} runs bare `pytest` (the installed package first): it may test other code"
                         + ("; the gate's flake re-run uses the gate's form" if key == "targeted_test" else ""),
                         f"ak config set commands.{key} '{merge._PYTEST_BARE_RE.sub(lambda _: form, cmd, count=1)}'")

        if self.cfg.get("commands.main_check"):
            from . import maincheck
            line = maincheck.status_line(self.root)
            self.add("warn" if line.startswith(("last check red", "main unchecked")) else "ok", "main check",
                     line or "not run yet (the next merge starts it)")
        elif self.cfg.get("commands.gate_slim"):
            self.add("warn", "main check", "commands.gate_slim is set but commands.main_check is empty: nothing "
                     "runs the full suite", "ak config set commands.main_check '<your full test command>'")

        if self.cfg.get("merge.area_tests") and "{files}" not in str(self.cfg.get("commands.gate_slim") or ""):
            self.add("warn", "area tests", "merge.area_tests is set but commands.gate_slim is empty or has no {files}: "
                     "risky changes still run the full gate", "ak config set commands.gate_slim '<your small gate> {files}'")

        from . import gatescript
        for line in gatescript.changed(self.root, self.cfg.data):
            self.add("warn", "gate script", line, "nothing to do if the edit was meant; else restore it from that history")

    def _gate_verified(self) -> str:
        """The background gate check `ak init` starts (state dir), else what an older init recorded."""
        from . import init_wizard as W
        d = W.gate_check(self.root, self.cfg.get("commands.gate") or "")
        return W.gate_check_text(d) if d else (self.cfg.get("commands.gate_verified") or "")

    def check_caps(self) -> None:
        mc = self.cfg.get("limits.max_chats")
        # max_chats is a ceiling, not sized to the laptop; usage pacing and the machine-safety limits
        # (mem_floor_gb, heavy/browser slots, load-aware waits) throttle below it.
        self.add("ok", "caps", f"max_chats {mc} (a ceiling: paced by usage; machine safety by mem_floor_gb "
                               f"{self.cfg.get('limits.mem_floor_gb'):g} GB and {self.cfg.get('limits.heavy_slots')} heavy slot(s))")
        dev = (self.cfg.roles().get("developer") or {}).get("cap")
        m = re.match(r"pass (\d+(?:\.\d+)?)s", self._gate_verified())
        if dev and m:
            rule = max(1, int(3600 / max(float(m.group(1)), 60) / 2))
            if dev > rule:
                self.add("warn", "caps", f"roles.developer.cap {dev} is above {rule}: a {m.group(1)}s gate "
                                         "merges about that many in parallel", f"ak config set roles.developer.cap {rule}")

    def check_secrets(self) -> None:
        kit = util.kit_dir(self.root)
        hits = []
        for f in sorted(kit.rglob("*")) if kit.is_dir() else []:
            if not f.is_file() or f.stat().st_size > 1_000_000:
                continue
            try:
                text = f.read_text()
            except (OSError, UnicodeDecodeError):
                continue
            rel = f.relative_to(self.root)
            for i, line in enumerate(text.splitlines(), 1):
                if any(r.search(line) for r in KEY_RES):
                    hits.append(f"{rel}:{i} (key-like string)")
                for e in EMAIL_RE.findall(line):
                    if not EMAIL_OK.search(e):
                        hits.append(f"{rel}:{i} (email address)")
        if hits:
            self.add("fail", "secrets", "; ".join(hits[:5]) + (f" (+{len(hits) - 5} more)" if len(hits) > 5 else ""),
                     ".agentrykit/ is committed: move keys to the environment and drop personal emails")
        else:
            self.add("ok", "secrets", "no emails or keys in .agentrykit/")

    def _size(self, name: str, n: int, cap: int, fix: str) -> None:
        status = "fail" if n > cap else "warn" if n > cap * NEAR else "ok"
        self.add(status, name, f"~{n} tokens (max {cap})", "" if status == "ok" else fix)

    # ---- token budget ----
    def check_sizes(self) -> None:
        tmax = self.cfg.get("budget.role_template_tokens_max")
        bmax = self.cfg.get("budget.brief_tokens_max")
        rmax = self.cfg.get("budget.rules_tokens_max")
        rules = util.kit_dir(self.root) / "rules.md"
        if rules.is_file():
            self._size("rules.md", util.estimate_tokens(rules.read_text()), rmax,
                       "shorten .agentrykit/rules.md; roles read it by number")
        else:
            self.add("warn", "rules.md", "missing", "ak init")
        learned = util.kit_dir(self.root) / "learned"
        for f in sorted(learned.glob("*.md")) if learned.is_dir() else []:
            self._size(f"learned {f.stem}", util.estimate_tokens(f.read_text(errors="replace")), bmax,
                       f"fold .agentrykit/learned/{f.name} into the role or prune old lines")
        cm = self.root / "CLAUDE.md"
        if cm.is_file():
            self._size("CLAUDE.md", util.estimate_tokens(cm.read_text(errors="replace")), CLAUDE_MD_MAX,
                       "every chat loads CLAUDE.md: move detail into docs and link it")
        R = _roles_module()
        for name in self.cfg.roles():
            if R is None:
                break
            try:
                raw = R.role_text(self.root, name)
                rendered = R.render_role(self.root, name, self.cfg.raw or None)
            except KeyError:
                self.add("fail", f"role {name}", "no template", f"ak roles add {name}")
                continue
            t, b = util.estimate_tokens(raw), util.estimate_tokens(rendered)
            if _imported(self.root, name):   # kept verbatim on purpose: size is reported, never a failure
                imax = self.cfg.get("budget.imported_brief_tokens_max") or 0
                over = bool(imax) and b > imax
                self.add("warn" if over else "ok", f"role {name}",
                         f"imported brief ~{b} tokens" + (f" (max {imax})" if imax else " (no limit set)"),
                         f"trim .agentrykit/roles/{name}.md or raise budget.imported_brief_tokens_max" if over else "")
                continue
            near = t > tmax * NEAR or b > bmax * NEAR
            # near the cap is news only to someone who edited the brief: the shipped one is not theirs to shorten
            try:
                own = raw.strip() != R.template(name).strip()
            except KeyError:      # a role of the project's own
                own = True
            status = "fail" if t > tmax or b > bmax else "warn" if near and own else "ok"
            self.add(status, f"role {name}", f"template ~{t}, brief ~{b} tokens (max {tmax}/{bmax})",
                     "" if status == "ok" else f"shorten .agentrykit/roles/{name}.md")
            for x in getattr(R, "stale_overrides", lambda *_: [])(self.root, name):
                self.add("warn", f"role {name} upgrade", f"shipped {x['source']} brief changed since your {x['layer']} "
                         f"override, see ak roles diff {name}", f"ak roles diff {name} --ack once merged")

    def project_text_tokens(self) -> tuple[int, list[str]]:
        return project_text_tokens(self.root, self.cfg)

    def check_budget(self) -> None:
        start_max = self.cfg.get("budget.start_tokens_max")
        after_max = self.cfg.get("budget.after_brief_tokens_max")
        strict = self.cfg.get("launch.strict_mcp")
        _, files = self.project_text_tokens()
        for name, role in self.cfg.roles().items():
            e = estimate_start_tokens(self.root, self.cfg, name)
            start, after, floor, proj, agent, mcp, skills = (e[k] for k in (
                "start", "after_brief", "floor", "project_text", "role_def", "mcp", "skills"))
            self.budget_rows.append({"role": name, "kind": role["kind"], **e})
            parts = f"floor {floor/1000:.1f}k ({e['floor_from']}) + project {proj/1000:.1f}k + role {agent/1000:.1f}k" \
                    f" + mcp {mcp/1000:.1f}k + skills {skills/1000:.1f}k"
            detail = f"start ~{start/1000:.1f}k (max {start_max/1000:.0f}k), after brief ~{after/1000:.1f}k " \
                     f"(max {after_max/1000:.0f}k)  [{parts}]"
            if e["budget_exempt"]:
                detail += f" (skills list of slash commands not counted; roles.{name}.slash_commands = false drops it)"
            start, after = start - e["budget_exempt"], after - e["budget_exempt"]
            over = start > start_max or after > after_max
            near = start > start_max * NEAR or after > after_max * NEAR
            if role["kind"] == "solo":
                # long-lived chats (lead/assistant) are not held to the worker start budget
                self.add("warn" if over else "ok", f"budget {name}", detail)
                continue
            fix = ""
            if over or near:
                hints = []
                if not strict:
                    hints.append("ak config set launch.strict_mcp true")
                elif role.get("connectors", True) is not False:
                    hints.append(f"ak config set roles.{name}.connectors false")
                if skills and not e["budget_exempt"]:
                    hints.append(f"drop roles.{name}.skills")
                if proj > 3000:
                    hints.append(f"shorten {', '.join(files)}")
                if e["servers"]:
                    hints.append(f"fewer MCP servers for {name}")
                fix = "; ".join(hints) or "measure the real floor with `ak doctor --probe`"
            self.add("fail" if over else "warn" if near else "ok", f"budget {name}", detail, fix)

    def probe(self, timeout: float = 180) -> None:
        """One tiny headless call with the real worker command; saves <state>/probe.json."""
        if self.runner is None and not util.which("claude"):
            self.add("fail", "probe", "claude not found")
            return
        roles = self.cfg.roles()
        role = "developer" if "developer" in roles else next(
            (n for n, r in roles.items() if r["kind"] == "team"), next(iter(roles), ""))
        try:
            tokens = probe_start_tokens(self.root, self.cfg, role, runner=self.runner, timeout=timeout)
        except ProbeError as e:
            self.add("fail", "probe", str(e))
            return
        saved = load_probe(self.cfg) or {}
        floor = saved.get("floor", 0)
        cur = self.cfg.get("budget.claude_floor_tokens")
        status = "ok" if tokens <= self.cfg.get("budget.start_tokens_max") else "fail"
        fix = f"ak config set budget.claude_floor_tokens {floor}" if abs(floor - cur) > 2000 else ""
        self.add(status, "probe", f"measured {role} start {tokens/1000:.1f}k (floor ~{floor/1000:.1f}k, "
                                  f"config says {cur/1000:.1f}k; saved {PROBE_FILE})", fix)

    # ---- plugins (only when plugins.json exists) ----
    def check_plugins(self) -> None:
        from agentrykit import plugin_api as PA
        try:
            checks = PA.doctor_checks(self.root, self.cfg.data if hasattr(self.cfg, "data") else dict(self.cfg))
        except Exception as e:  # a plugin problem is a line, never a doctor crash
            checks = [PA.Check("warn", "plugins", f"plugin checks raised {type(e).__name__}: {e}")]
        for c in checks:
            self.add(c.status, c.name, c.detail, c.fix)

    def run(self, probe: bool = False) -> int:
        from . import strict_migrate
        self.safety = strict_migrate.safety_line(self.cfg.raw if self.cfg is not None else {})
        self.check_tools()
        self.check_repo()
        self.check_strict()
        if self.cfg is not None and self.check_config():
            self.check_state()
            self.check_top_role()
            self.check_claude_login()
            self.check_restarts()
            self.check_guard()
            self.check_login()
            self.check_trust()
            self.check_watcher()
            self.check_gate_nice()
            self.check_stuck()
            self.check_connectors()
            self.check_identity()
            self.check_worktrees()
            self.check_commands()
            self.check_caps()
            self.check_secrets()
            self.check_sizes()
            self.check_budget()
            self.check_plugins()
            self.check_registry()
            self.check_home()
            self.check_shims()
            if probe:
                self.probe()
        return 1 if any(c.status == "fail" for c in self.checks) else 0


KILL_SCAN_MAX_FILES, KILL_SCAN_MAX_BYTES = 5000, 512 * 1024
_KILL_SKIP = (".md", ".txt", ".lock", ".json", ".svg", ".png", ".jpg", ".gif", ".pdf", ".zip", ".gz")


def tmux_kill_lines(text: str) -> list[int]:
    """Line numbers that kill a tmux server, session or window without naming its own socket: any
    kill-server, and a kill-session/kill-window with no -t target (that one is the pane's own)."""
    from .guard import TMUX_KILL_CALL, TMUX_KILL_RAW
    out = []
    for n, line in enumerate(text.splitlines(), 1):
        if "kill-" not in line or "ak: tmux-kill-ok" in line:
            continue
        m = re.search(TMUX_KILL_RAW, line) or re.search(TMUX_KILL_CALL, line)
        if m and ("kill-server" in m.group(0) or not re.search(r"""[\s"',]-t(?:[\s"'=]|$)""", line[m.end():])):
            out.append(n)
    return out


def scan_tmux_kills(root: Path) -> list[str]:
    """`path:line` for every tracked text file line `tmux_kill_lines` flags (scripts, code, tests, CI)."""
    r = util.run(["git", "-C", str(root), "ls-files", "-z"])
    if r.returncode != 0:
        return []
    out = []
    for f in r.stdout.split("\0")[:KILL_SCAN_MAX_FILES]:
        p = Path(root) / f
        if not f or f.lower().endswith(_KILL_SKIP):
            continue
        try:
            if p.stat().st_size > KILL_SCAN_MAX_BYTES:
                continue
            text = p.read_text(errors="replace")
        except OSError:
            continue
        out += [f"{f}:{n}" for n in tmux_kill_lines(text)]
    return out


ALLOT_STALE_MIN = 5          # dispatch ignores an allot.json this old
HOME_SESSION = "agentrykit-home"


def _home_dir() -> Path:
    from . import projects as PJ
    return PJ.home_dir()


def _home_session_up() -> bool:
    if not shutil.which("tmux"):
        return False
    return subprocess.run(["tmux", "-u", "has-session", "-t", f"={HOME_SESSION}"], capture_output=True).returncode == 0


def _alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _pid_in(f: Path) -> int | None:
    try:
        pid = int(f.read_text().strip() or 0)
    except (OSError, ValueError):
        return None
    return pid if _alive(pid) else None


def _web_pid(f: Path) -> int | None:
    try:
        pid = int(json.loads(f.read_text()).get("pid") or 0)
    except (OSError, ValueError, AttributeError, TypeError):
        return None
    if not _alive(pid):
        return None
    try:            # a stale web.json whose pid now runs another program is not the page
        cmd = procfs.read(pid, "cmdline").split(b"\0")
    except OSError:
        return pid
    return pid if b"agentrykit" in cmd and b"--serve" in cmd else None


def _allot_age_min(f: Path) -> float | None:
    import datetime as _dt
    try:
        at = _dt.datetime.fromisoformat(json.loads(f.read_text())["at"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if at.tzinfo is None:
        at = at.astimezone()
    return max(0.0, (_dt.datetime.now().astimezone() - at).total_seconds() / 60)


class ProbeError(Exception):
    pass


def run_checks(root: Path, cfg: C.Config | None, probe: bool = False, runner: Runner | None = None,
               machine: tuple[int, float] | None = None) -> list[Check]:
    """All doctor checks for one project. `runner` replaces util.run for the probe."""
    d = Doctor(root, cfg, machine=machine, runner=runner)
    if cfg is None:
        d.add("fail", "config", f"{util.config_path(root)} not loaded", "ak init")
    d.run(probe=probe)
    return d.checks


def project_text_tokens(root: Path, cfg: C.Config) -> tuple[int, list[str]]:
    """CLAUDE.md files a chat in this repo loads at start."""
    files = [root / "CLAUDE.md", root / ".claude" / "CLAUDE.md", root / "CLAUDE.local.md"]
    sources = cfg.get("launch.setting_sources") or ""
    if "user" in sources.split(",") or not sources:
        cdir = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
        files.append(cdir / "CLAUDE.md")
    seen, total = [], 0
    for f in files:
        if f.is_file():
            total += util.estimate_tokens(f.read_text(errors="replace"))
            seen.append(str(f.relative_to(root)) if f.is_relative_to(root) else str(f))
    return total, seen


def load_probe(cfg: C.Config) -> dict | None:
    try:
        data = json.loads((cfg.state_dir / PROBE_FILE).read_text())
        return data if isinstance(data, dict) and isinstance(data.get("floor"), int) else None
    except (OSError, ValueError):
        return None


def estimate_start_tokens(root: Path, cfg: C.Config, role: str) -> dict:
    """The parts of a worker's first-call context and their sum; tokens = bytes / 4."""
    r = cfg.role(role)
    saved = load_probe(cfg)
    floor = saved["floor"] if saved else cfg.get("budget.claude_floor_tokens")
    proj, _ = project_text_tokens(root, cfg)
    agent = 0
    R = _roles_module()
    if R is not None:
        try:
            agent = util.estimate_tokens(R.render_agent(root, role, cfg.raw or None))
        except KeyError:
            agent = 0
    servers = sorted(set(cfg.get("mcp.default") or []) | set(r.get("mcp") or []))
    strict = cfg.get("launch.strict_mcp") and r.get("connectors", True) is False
    mcp = len(servers) * PER_MCP_SERVER + (0 if strict else AMBIENT_MCP)
    slash = r.get("skills") or (cfg.get("launch.slash_commands") is not False and r.get("slash_commands", True) is not False)
    skills = SKILLS_LIST if slash else 0
    # the skills list of the default slash commands is the owner's choice: shown, not held to the budget
    exempt = 0 if r.get("skills") else skills
    start = floor + proj + agent + mcp + skills + GIT_STATUS
    return {"floor": floor, "floor_from": "probe" if saved else "config", "project_text": proj,
            "role_def": agent, "servers": servers, "mcp": mcp, "skills": skills, "git_status": GIT_STATUS,
            "start": start, "after_brief": start + TICKET_PACKET + RULE_BY_NUMBER, "budget_exempt": exempt}


def _usage_tokens(stdout: str) -> int:
    try:
        data = json.loads(stdout.strip().splitlines()[-1])
        u = data.get("usage") or {}
        return int(u.get("input_tokens", 0)) + int(u.get("cache_creation_input_tokens", 0)) + \
            int(u.get("cache_read_input_tokens", 0))
    except (ValueError, IndexError, TypeError, AttributeError):
        raise ProbeError("could not read usage from claude's JSON output") from None


def probe_start_tokens(root: Path, cfg: C.Config, role: str, runner: Runner | None = None,
                       timeout: float = 180) -> int:
    """Run the real worker command once, headless on haiku with the prompt `ok`; return the first-call
    context and save {at, role, tokens, claude_version, floor} in <state>/probe.json."""
    from . import launch
    run = runner or util.run
    state = cfg.state_dir
    try:
        argv, env = launch.build_command(root, cfg.tree(), state, role, model="haiku", message="ok")
    except Exception as e:   # noqa: BLE001 - LaunchError, a bad role: report it
        raise ProbeError(f"cannot build the {role} command: {e}") from None
    argv = argv[:-1] + ["-p", "ok", "--output-format", "json", "--max-turns", "1"]
    r = run(argv, cwd=root, env=env, timeout=timeout)
    if r.returncode != 0:
        raise ProbeError((r.stderr or r.stdout or "").strip()[:300] or f"exit {r.returncode}")
    tokens = _usage_tokens(r.stdout)
    e = estimate_start_tokens(root, cfg, role)
    ours = e["project_text"] + e["role_def"] + e["servers"].__len__() * PER_MCP_SERVER + e["skills"]
    v = run(["claude", "--version"], timeout=30)
    data = {"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "role": role, "tokens": tokens,
            "claude_version": (v.stdout or "").strip() if v.returncode == 0 else "",
            "floor": max(0, tokens - ours)}
    util.atomic_write(state / PROBE_FILE, json.dumps(data, indent=1) + "\n")
    return tokens


def _roles_module():
    try:
        from . import roles as R
        return R
    except ImportError:
        return None


def _guard_self_test(G, root: Path) -> str | None:
    """None when the installed hook would block a push; else what is wrong."""
    st = getattr(G, "self_test", None)
    if st:
        try:
            r = st(root)
        except Exception as e:   # noqa: BLE001 - report, don't crash doctor
            return f"guard self-test crashed: {e}"
        return None if r in (None, True, "") else (r if isinstance(r, str) else "guard self-test failed")
    decide = getattr(G, "decide", None)
    if not decide:
        return None
    ev = {"tool_name": "Bash", "cwd": str(root), "tool_input": {"command": "git push --force origin main"}}
    try:
        return None if decide(ev) else "the guard lets `git push --force` through"
    except Exception as e:   # noqa: BLE001
        return f"guard self-test crashed: {e}"


def _guard_in_settings(root: Path) -> bool:
    """Fallback check: a PreToolUse hook mentioning agentrykit + guard in the project's Claude settings."""
    for name in ("settings.json", "settings.local.json"):
        p = root / ".claude" / name
        try:
            data = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        for entry in (data.get("hooks") or {}).get("PreToolUse") or []:
            for h in entry.get("hooks") or []:
                cmd = str(h.get("command", ""))
                if "guard" in cmd and "agentrykit" in cmd:
                    return True
    return False


def _first_exe(cmd: str) -> str | None:
    try:
        words = shlex.split(cmd)
    except ValueError:
        return None
    for w in words:
        if "=" in w and not w.startswith(("./", "/")):
            continue            # FOO=bar prefixes
        return w
    return None


def _exe_found(exe: str, root: Path) -> bool:
    if "/" in exe:
        return (root / exe).exists() or Path(exe).exists()
    return util.which(exe) is not None or exe in ("cd", "true", "false", "test", "[", "echo", "exit")


MARK = {"ok": "ok  ", "warn": "warn", "fail": "FAIL", "info": "info"}


def _interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


COLOUR = {"fail": term.LOUD, "warn": "33"}


def _show(d: Doctor, a) -> None:
    """Failures, then warnings, then the rest; the ok rows fold into one count line unless -v (all rows,
    in order). FAIL and warn are coloured on a terminal (not with NO_COLOR or TERM=dumb)."""
    on = term.colour_on(sys.stdout)
    verbose = getattr(a, "verbose", False)
    order = {"fail": 0, "warn": 1}
    rows = d.checks if verbose else sorted(d.checks, key=lambda c: order.get(c.status, 2))
    n_ok = 0
    if isinstance(getattr(d, "safety", None), str):      # the tier is the first line
        print(d.safety)
    for c in rows:
        if c.status == "ok" and (a.quiet or not verbose):
            n_ok += 1
            continue
        print(f"{term.paint(MARK[c.status], COLOUR.get(c.status, ''), on)}  {c.name:<18} {c.detail}")
        if c.fix:
            print(f"      {'tip' if c.status == 'ok' else 'fix'}: {c.fix}{'  (ak doctor --fix can do it)' if c.fixable else ''}")
    if n_ok and not a.quiet:
        print(f"{MARK['ok']}  {n_ok} checks passed (`ak doctor -v` lists them)")


def cmd_doctor(a) -> int:
    root = util.find_project_root() if not a.dir else Path(a.dir).resolve()
    if root is None:
        root = Path.cwd()
    cfg, err, fix = None, "", "ak init"
    try:
        cfg = C.load(root, required=True)
    except C.ConfigError as e:
        err = str(e)
        if e.path is not None:      # the file is there but does not parse: init would refuse it too
            fix = f"fix line {e.line} of {e.path}" if e.line else f"fix {e.path} (it is not valid TOML)"
    from . import login as LG

    def check() -> tuple[Doctor, int]:
        d = Doctor(root, cfg)
        d.login = lambda acct: LG.status(acct)
        if cfg is None:
            d.add("fail", "config", err, fix)
        return d, d.run(probe=a.probe)

    d, rc = check()
    if getattr(a, "fix", False) and not a.json and d.fixers:
        _show(d, a)
        print()
        if not a.yes and not _interactive():
            print("nothing changed: run `ak doctor --fix` in a terminal to confirm each fix, or add --yes")
            return rc
        fixed = 0
        for i, fixer in d.fixers.items():
            c = d.checks[i]
            if not a.yes and input(f"fix {c.name} ({c.detail})? [y/N] ").strip().lower() not in ("y", "yes"):
                continue
            try:
                print(f"fixed {c.name}: {fixer()}")
                fixed += 1
            except Exception as e:  # noqa: BLE001  one failing fix is said, the rest still run
                print(f"could not fix {c.name}: {e}")
        if not fixed:
            return rc
        print()
        d, rc = check()
    if a.json:
        print(json.dumps({"ok": rc == 0, "safety": getattr(d, "safety", None), "checks": [asdict(c) for c in d.checks], "budget": d.budget_rows}, indent=2))
        return rc
    _show(d, a)
    n_fail = sum(c.status == "fail" for c in d.checks)
    n_warn = sum(c.status == "warn" for c in d.checks)
    print(f"\n{'ready' if rc == 0 else 'not ready'}: {n_fail} failed, {n_warn} warning(s)")
    return rc


def register(sub) -> None:
    p = sub.add_parser("doctor", help="check tools, config, guard and the worker token budget")
    p.add_argument("--probe", action="store_true",
                   help="also run one tiny headless claude call to measure the real start (uses a few tokens)")
    p.add_argument("--json", action="store_true")
    p.add_argument("--quiet", "-q", action="store_true", help="show only warnings and failures")
    p.add_argument("--verbose", "-v", action="store_true", help="list every check in order, the ok ones too")
    p.add_argument("--fix", action="store_true", help="offer to apply each fix doctor knows how to make")
    p.add_argument("--yes", "-y", action="store_true", help="with --fix: apply them without asking")
    p.add_argument("--dir", help="project directory (default: here)")
    p.set_defaults(func=cmd_doctor)


def _imported(root, name: str) -> bool:
    try:
        from agentrykit import kit_import
    except ImportError:
        return False
    return kit_import.is_imported(root, name)
