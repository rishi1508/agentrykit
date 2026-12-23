"""`ak strict on|off|remove|status`: moving a machine into the strict tier and back.

`ak strict on` (owner terminal; prints every step; `--dry-run` only prints them):

1. refuses while a ticket is in progress (`--park` parks them; their branches are kept);
2. `ak strict setup` for whatever of it is still missing (users, group, sudoers, dirs, the shared Claude config dirs);
3. moves the trust hashes from the project state dir into `_owner/trust/`;
4. `chmod -R go-rwx` on the kit's state, refusing a filesystem that ignores modes;
5. refreshes the agent mirror of each project and puts every ticket branch with work of its own into it, so a
   parked ticket resumes in its clone (needs the owner in `ak-agents`: a new group counts after a new login);
6. says when a shared config dir has no owner login yet;
7. writes `_owner/safety.json` (tier strict, the owner's uid);
8. starts `akd` and runs `ak doctor`: `ak up` starts no chat in the strict tier until it passes.

`ak strict off` brings each clone's commits back to its ticket branch (a fast-forward only; otherwise they stay in
`refs/agentrykit/incoming/<ticket>`), drops the record and stops `akd`; the users stay. `ak strict remove` does
that, then deletes the users, the group, the sudoers file, the agents' dirs and the config dirs' ACLs. Neither
deletes a worktree.
"""
from __future__ import annotations

import grp
import os
import pwd
import subprocess
import sys
from pathlib import Path
from typing import Callable

from . import owner
from . import strict
from . import strict_setup as SS
from . import util

Out = Callable[[str], None]
ON, OFF = "ak strict on", "ak strict off"


# ---------- the first line of `ak doctor` ----------

def safety_line(cfg) -> str:
    if strict.tier() == strict.STRICT:
        return f"safety: strict (agents run as {strict.AGENT_USER})"
    from . import contained
    raw = getattr(cfg, "raw", cfg) or {}
    m = ((raw.get("launch") or {}) if isinstance(raw, dict) else {}).get("sandbox")
    if (m or "auto") != "off" and contained.unavailable() is None:
        return "safety: contained (chats run as you, inside the OS sandbox)"
    return "safety: guard only — agents run as you; see SAFETY.md"


def doctor_result(root: Path | None = None) -> tuple[int, list[str]]:
    """(exit code, the failing rows) of `ak doctor` for this project."""
    from . import config as C
    from . import doctor as D
    root = root or util.find_project_root() or Path.cwd()
    try:
        cfg = C.load(root, required=True)
    except C.ConfigError as e:
        return 1, [f"FAIL  config  {e}"]
    d = D.Doctor(root, cfg)
    rc = d.run()
    return rc, [f"FAIL  {c.name}  {c.detail}" for c in d.checks if c.status == "fail"]


def up_gate(out: Out = print) -> int:
    """`ak up` in the strict tier: nothing starts until `ak doctor` passes."""
    if strict.tier() != strict.STRICT:
        return 0
    rc, fails = doctor_result()
    if rc == 0:
        return 0
    for f in fails:
        out(f)
    out("Nothing started: in the strict tier `ak up` waits until `ak doctor` passes.")
    return 1


# ---------- what `on` and `off` work on ----------

def roots(here: Path | None) -> list[Path]:
    """Every registered project still on disk, and this one."""
    from . import registry as R
    out: list[Path] = []
    try:
        out = [p.root for p in R.load() if not p.missing]
    except Exception:  # noqa: BLE001  a broken registry must not hide this project
        out = []
    if here is not None and util.config_path(here).is_file():
        out.append(here)
    seen, uniq = set(), []
    for r in out:
        k = os.path.realpath(r)
        if k not in seen:
            seen.add(k)
            uniq.append(Path(r))
    return uniq


def _board(root: Path):
    from . import board as B
    return B.Board(B.kit_state_dir(root, B.kit_config(root)))


def in_progress(rs: list[Path]) -> list[tuple[Path, str]]:
    return [(r, t["id"]) for r in rs for t in _board(r).all() if t.get("status") == "in-progress"]


def _busy(rs, park: bool, dry_run: bool, verb: str, out: Out) -> bool:
    """True when the switch must not go on (step 1)."""
    busy = in_progress(rs)
    if not busy:
        return False
    names = ", ".join(t for _, t in busy)
    if not park:
        out(f"{verb}: refused, in progress: {names}. Let them finish, or add --park "
            "(each is parked; its branch is kept and it resumes later)")
        return True
    for r, t in busy:
        out(f"park {t} ({r.name})")
        if not dry_run:
            _board(r).update(t, status="parked", note=f"parked by `{verb}`: chats switch to the strict tier's "
                             "user; it resumes from its branch", by_owner=True)
    return False


def _in_group() -> bool:
    try:
        gid = grp.getgrnam(SS.GROUP).gr_gid
    except KeyError:
        return False
    return gid in os.getgroups() or os.getegid() == gid


def state_paths(rs: list[Path]) -> list[Path]:
    """The kit's state: the owner's (_owner, _home and the projects' under XDG state) and each project's own."""
    from . import ownerstate
    from . import projects as PJ
    ps = [util.xdg_state_home() / util.APP, ownerstate.owner_dir(), PJ.home_dir()]
    ps += [util.state_dir(r, create=False) for r in rs]
    return [p for p in dict.fromkeys(ps) if p.exists()]


def _go_rwx(p: Path) -> None:
    for d, dirs, files in os.walk(p):
        for n in [d, *(os.path.join(d, f) for f in files)]:
            if os.path.islink(n):
                continue
            m = os.stat(n).st_mode
            if m & 0o077:
                os.chmod(n, m & ~0o077 & 0o7777)


def move_trust(root: Path, dry_run: bool) -> str | None:
    from . import trust
    old, new = trust._old_file(root), trust._file(root)
    if not old.exists():
        return None
    if not dry_run:
        if not new.exists():
            from . import ownerstate
            ownerstate._write(new, old.read_text())
        old.unlink()
    return f"trust: {old} -> {new}"


def seed_candidates(root: Path, main: str) -> list[str]:
    """Tickets whose `agentrykit/<ticket>` branch has commits main lacks."""
    from ._ccommon import BRANCH_PREFIX, git
    from .clones import NAME
    refs = git("for-each-ref", "--format=%(refname:short)", f"refs/heads/{BRANCH_PREFIX}", cwd=root).split()
    out = []
    for br in refs:
        t = br[len(BRANCH_PREFIX):]
        if NAME.fullmatch(t) and subprocess.run(["git", "merge-base", "--is-ancestor", br, main], cwd=root,
                                                capture_output=True).returncode != 0:
            out.append(t)
    return out


# ---------- on ----------

def turn_on(here: Path | None, *, dry_run: bool = False, park: bool = False, out: Out = print, host=None,
            runner=None, setup=None, start_akd=None, stop_akd=None, doctor=None, in_group=None,
            login=None) -> int:
    why = owner.owner_only(ON)
    if why:
        out(why)
        return 2
    from . import board as B
    from . import clones
    from ._ccommon import cfg_get
    host = host or SS.Host()
    rs = roots(here)
    say = (lambda s: out(f"would: {s}")) if dry_run else out

    if _busy(rs, park, dry_run, ON, out):                                                      # 1
        return 1
    say("ak strict setup: the users, group, sudoers file and dirs still missing")             # 2
    rc = (setup or _setup)(dry_run)
    if rc:
        out(f"{ON}: stopped; `ak strict setup` did not finish")
        return 1
    for p in state_paths(rs):                                                                  # 4 (checked first)
        kind = SS.no_modes(host, str(p))
        if kind:
            out(f"{ON}: refused, {p} is on {kind}, which ignores Unix permissions (move it under /home; in WSL2 "
                "keep it out of /mnt/c)")
            return 1
    for r in rs:                                                                               # 3
        moved = move_trust(r, dry_run)
        if moved:
            say(moved)
    for p in state_paths(rs):                                                                  # 4
        say(f"chmod -R go-rwx {p}")
        if not dry_run:
            _go_rwx(p)
    if not dry_run and not (in_group or _in_group)():
        out(f"you are not in {SS.GROUP} in this login yet: log out and in once, then run `{ON}` again "
            "(the steps above are done and are not repeated)")
        return 1
    for r in rs:                                                                               # 5
        cfg = B.kit_config(r)
        main = cfg_get(cfg, "project.main_branch", "main")
        say(f"agent mirror of {r.name} from a bundle of {main}")
        tickets = seed_candidates(r, main)
        if not dry_run:
            try:
                clones.refresh_mirror(r, cfg, runner=runner)
            except clones.CloneError as e:
                out(f"{ON}: stopped at the mirror of {r.name}: {e}")
                return 1
        for t in tickets:
            say(f"{t} resumes in a clone: its branch goes into the mirror")
            if not dry_run:
                try:
                    clones.seed(r, cfg, t, runner=runner)
                except clones.CloneError as e:
                    out(f"{ON}: stopped at {t}: {e}")
                    return 1
    from . import login as LG                                                                  # 6
    check = login or LG.status
    if not dry_run:
        for d in SS.default_claude_dirs():
            if check(d)[0] == "out":
                out(f"{d}: no Claude login yet. As yourself, once: CLAUDE_CONFIG_DIR={d} claude auth login")
    say(f"safety: strict, owner uid {os.getuid()} (written to the owner's own state)")       # 7
    if not dry_run:
        strict.record(strict.STRICT)
    say("start akd (the owner broker); `ak akd unit` makes it a login service")              # 8
    if dry_run:
        say("run ak doctor; ak up waits until it passes")
        out("dry run: nothing changed")
        return 0
    out((start_akd or _start_akd)())
    rc, fails = (doctor or (lambda r: doctor_result(r)))(here or (rs[0] if rs else None))
    if rc == 0:
        out("strict tier on: ak doctor passes, `ak up` starts chats as " + strict.AGENT_USER)
        return 0
    for f in fails:
        out(f)
    out("strict tier on, but `ak up` starts nothing until `ak doctor` passes (fix the rows above)")
    return 1


def _setup(dry_run: bool) -> int:
    from types import SimpleNamespace
    return SS.cmd_setup(SimpleNamespace(dry_run=dry_run, yes=False, owner=None, claude_dir=[], update=False,
                                        fix=False))


def _start_akd() -> str:
    from . import akd
    return akd.start()


def _stop_akd() -> str:
    from . import akd
    return akd.stop()


# ---------- off ----------

def bring_home(root: Path, cfg, out: Out, runner=None) -> None:
    """Each clone's commits back on its ticket branch, by fast-forward only."""
    from . import clones
    from ._ccommon import ticket_branch
    for c in clones.list_clones(root, runner=runner):
        t = c["ticket"]
        ref = clones.bring_back(root, t, cfg, runner=runner)
        if not ref:
            continue
        br = ticket_branch(t)
        have = subprocess.run(["git", "rev-parse", "--verify", "-q", f"refs/heads/{br}"], cwd=root,
                              capture_output=True, text=True).stdout.strip()
        ff = not have or subprocess.run(["git", "merge-base", "--is-ancestor", have, ref], cwd=root).returncode == 0
        r = subprocess.run(["git", "branch", "-f", br, ref], cwd=root, capture_output=True, text=True) if ff else None
        if r is not None and r.returncode == 0:
            out(f"{t}: the clone's commits are on {br}")
        else:
            out(f"{t}: {br} went its own way (or is checked out); the clone's commits are in {ref}")


def turn_off(here: Path | None, *, dry_run: bool = False, park: bool = False, out: Out = print, runner=None,
             stop_akd=None, **_ignored) -> int:
    why = owner.owner_only(OFF)
    if why:
        out(why)
        return 2
    from . import board as B
    from . import clones
    rs = roots(here)
    if _busy(rs, park, dry_run, OFF, out):
        return 1
    for r in rs:
        out(f"{'would: ' if dry_run else ''}bring the clones of {r.name} back to their ticket branches")
        if not dry_run:
            try:
                bring_home(r, B.kit_config(r), out, runner=runner)
            except clones.CloneError as e:
                out(f"{OFF}: stopped at {r.name}: {e}")
                return 1
    if dry_run:
        out("would: drop the strict record and stop akd\ndry run: nothing changed")
        return 0
    strict.safety_file().unlink(missing_ok=True)
    out((stop_akd or _stop_akd)())
    out("strict tier off: chats run as you again (users kept; `ak strict remove` deletes them). "
        "Old worktrees and clones are left in place.")
    return 0


# ---------- remove ----------

def remove_plan(owner_name: str, claude_dirs: list[str], host=None, *, home: str = "") -> list[SS.Step]:
    """Undo `ak strict setup` (whatever of it is there). ACLs go first: setfacl needs the group's name."""
    host = host or SS.Host()
    mac = SS._mac(host)
    sudo = ["sudo"]
    steps: list[SS.Step] = []
    if mac:
        users = [u for u in (SS.AGENT, SS.GATE) if mac.user_exists(host, u)]
        group = mac.group_members(host) is not None
    else:
        pw, gr = SS._db(host, "/etc/passwd"), SS._db(host, "/etc/group")
        users = [u for u in (SS.AGENT, SS.GATE) if u in pw]
        group = SS.GROUP in gr
    if group and not mac:
        for d in claude_dirs:
            cmds = [["setfacl", "-R", "-x", f"g:{SS.GROUP},d:g:{SS.GROUP}", d]]
            cmds += [["setfacl", "-x", f"g:{SS.GROUP}", up] for up in SS._ancestors(d, home)]
            steps.append(SS.Step(f"{d} no longer shared with {SS.GROUP}", cmds))
    sud = SS.sudoers_name(owner_name)
    if host.read(sud) is not None:
        steps.append(SS.Step(f"{sud} removed", [sudo + ["rm", "-f", sud]]))
    for u in users:
        cmd = (["sysadminctl", "-deleteUser", u] if mac else ["userdel", "--remove", u])
        steps.append(SS.Step(f"user {u} and its home (mirror, clones) deleted", [sudo + cmd]))
    if group:
        cmd = ["dseditgroup", "-o", "delete", SS.GROUP] if mac else ["groupdel", SS.GROUP]
        steps.append(SS.Step(f"group {SS.GROUP} deleted", [sudo + cmd]))
    for p in ("/opt/agentrykit", f"{SS.STATE_BASE}/{owner_name}"):
        if host.stat(p) is not None:
            steps.append(SS.Step(f"{p} deleted", [sudo + ["rm", "-rf", p]]))
    if not mac:
        for deny in ("/etc/cron.deny", "/etc/at.deny"):
            if any(u in (host.read(deny) or "").split() for u in (SS.AGENT, SS.GATE)):
                steps.append(SS.Step(f"{SS.AGENT}, {SS.GATE} out of {deny}",
                                     [sudo + ["sed", "-i", f"/^{SS.AGENT}$/d;/^{SS.GATE}$/d", deny]]))
    return steps


def remove(here: Path | None, *, dry_run: bool = False, yes: bool = False, host=None, owner: str | None = None,
           claude_dirs: list[str] | None = None, home: str | None = None, off=None, out: Out = print) -> int:
    host = host or SS.Host()
    name = owner or pwd.getpwuid(os.getuid())[0]
    if off or strict.tier() == strict.STRICT:            # the clones' work comes home before the users go
        rc = (off or (lambda **kw: turn_off(here, **kw)))(dry_run=dry_run, out=out)
        if rc:
            out("ak strict remove: stopped (`ak strict off` did not finish); nothing deleted")
            return rc
    steps = remove_plan(name, claude_dirs if claude_dirs is not None else SS.default_claude_dirs(), host,
                        home=home if home is not None else str(Path.home()))
    if not steps:
        out("strict tier: nothing installed to remove")
        return 0
    out(f"ak strict remove: {len(steps)} step(s)\n")
    for s in steps:
        out("\n".join(s.lines()))
    if dry_run:
        out("\ndry run: nothing changed")
        return 0
    if not yes:
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            out("nothing changed: run it in a terminal to confirm, or add --yes")
            return 1
        if input("run these? [y/N] ").strip().lower() not in ("y", "yes"):
            out("nothing changed")
            return 1
    return SS.apply(steps, host, out=out)


# ---------- status and the commands ----------

def status_lines(host=None) -> list[str]:
    from . import board as B
    try:
        cfg = B.kit_config(B.project_root())
    except Exception:  # noqa: BLE001  outside a project: the machine's tier still has an answer
        cfg = {}
    lines = [safety_line(cfg)]
    inst = SS.installed(host or SS.Host())
    lines.append(f"setup: {'done' if inst else 'not done'} (users {SS.AGENT}, {SS.GATE})")
    if strict.tier() == strict.STRICT:
        from . import akd
        lines.append(akd.status_text())
        lines.append("next: `ak doctor` (ak up starts chats only while it passes)")
    else:
        lines.append(f"next: `{ON}` (--dry-run shows every step first)")
    return lines


def cmd_status(a) -> int:
    for ln in status_lines():
        print(ln)
    return 0


def _here() -> Path | None:
    return util.find_project_root()


def cmd_on(a) -> int:
    return turn_on(_here(), dry_run=a.dry_run, park=a.park)


def cmd_off(a) -> int:
    return turn_off(_here(), dry_run=a.dry_run, park=a.park)


def cmd_remove(a) -> int:
    why = owner.owner_only("ak strict remove")
    if why:
        print(why, file=sys.stderr)
        return 2
    return remove(_here(), dry_run=a.dry_run, yes=a.yes)


def register(ss) -> None:
    """The verbs under `ak strict` (strict_setup.register makes the parser)."""
    for name, fn, text in (("on", cmd_on, "switch this machine to the strict tier"),
                           ("off", cmd_off, "back to chats running as you; the users stay")):
        p = ss.add_parser(name, help=text)
        p.add_argument("--dry-run", action="store_true", help="print every step, change nothing")
        p.add_argument("--park", action="store_true", help="park tickets in progress instead of refusing")
        p.set_defaults(func=fn)
    p = ss.add_parser("remove", help="`off`, then delete the ak-agent/ak-gate users, group, sudoers file and dirs")
    p.add_argument("--dry-run", action="store_true", help="print every step, change nothing")
    p.add_argument("--yes", "-y", action="store_true", help="run without asking")
    p.set_defaults(func=cmd_remove)
    p = ss.add_parser("status", help="the tier, the setup and akd")
    p.set_defaults(func=cmd_status)
