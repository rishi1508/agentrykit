"""Strict tier: a ticket lands on main only through the owner's side, after a gate run as `ak-gate`.

`land(root, ticket)` runs as the owner (in `akd` for a chat's `ak merge`, or in the owner's own `ak merge` /
`ak do`):

1. the clone's branch comes back as a verified bundle into `refs/agentrykit/incoming/<ticket>`
   (agentrykit/clones.py); the owner's git never reads the agent's repo;
2. protected paths and a ticket waiting for the owner need the owner's signed approval of that tip, **also when
   akd (the owner's uid) asks for a chat** (`chat=True`), and main must be where the last gate left it;
3. under the gate slot, the tip is rebased onto main in an owner-only scratch worktree (a conflict goes back to
   the worker), and named `refs/agentrykit/candidate/<ticket>`;
4. the gate runs as `ak-gate` in a fresh checkout of exactly that commit, under `~ak-gate/runs/<run-id>/`: the
   gate user's own mirror of main is refreshed from a bundle, the candidate comes in a second bundle, and the
   command is `commands.gate` (and `commands.worktree_setup` before it) from **main's** config, which the owner
   checked through trust, never the branch's. Workers cannot write that checkout (another uid). The owner reads
   the exit code and keeps the log;
5. main moves by compare-and-swap from the sha the candidate was rebased on, then `record_main`. If main moved
   meanwhile, rebase and gate again (`merge.rebase_retries`). With `merge.push`, main then goes to the remote
   (agentrykit/strict_push.py). PR mode (`merge.mode = "pr"`, row 10) rebases onto the remote's main instead,
   pushes the gated candidate to the ticket branch from the owner's repo and opens the PR; main never moves.

Gate side (`ak-gate-entry repo head|fetch …`, `ak-gate-entry run …`): `gate_main`, run as `ak-gate` only.
"""
from __future__ import annotations

import contextlib
import os
import pwd
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Callable

from agentrykit import clones, gatescript, ownerstate, slots, trust
from agentrykit import merge as M
from agentrykit import strict_setup as SS
from agentrykit._ccommon import GitError, cfg_get, git, load_config, log_event, state_dir, ticket_branch

GATE_HOME = SS.GATE_HOME
GATE_ENTRY = ["sudo", "-n", "-u", SS.GATE, f"{SS.LIBEXEC}/ak-gate-entry"]
CANDIDATE = "refs/agentrykit/candidate/"
REMOTE_MAIN = "refs/agentrykit/remote-main"
TIMED_OUT = 124
TAIL_LINES = 15

GateRunner = Callable[..., subprocess.CompletedProcess]


# ---------- owner side

def run_gate(args: list[str], *, log: Path | None = None, timeout: float | None = None) -> subprocess.CompletedProcess:
    """One gate-side verb through sudo and the root-owned entry. With `log`, its output goes to that file."""
    if log is None:
        return subprocess.run(GATE_ENTRY + args, stdin=subprocess.DEVNULL, capture_output=True, text=True)
    with log.open("w") as fh:
        try:
            return subprocess.run(GATE_ENTRY + args, stdin=subprocess.DEVNULL, stdout=fh,
                                  stderr=subprocess.STDOUT, timeout=timeout)
        except subprocess.TimeoutExpired:      # the gate side's own timer failed; sudo relays the SIGKILL's TERM
            fh.write("\n[ak] the gate did not stop at its timeout\n")
            return subprocess.CompletedProcess(args, TIMED_OUT)


def gate_mirror(pid: str) -> Path:
    return Path(GATE_HOME) / "repos" / f"{pid}.git"


def _tail(log: Path) -> str:
    return "\n".join(log.read_text(errors="replace").splitlines()[-TAIL_LINES:]) if log.exists() else ""


def rebase_candidate(root: Path, tip: str, main: str, ticket: str) -> tuple[str, list[str]]:
    """(candidate sha, []) with `tip` replayed onto main, or ("", conflicted files). In an owner-only scratch
    worktree of the main repo: the agent's commits are data here, the repo config is the owner's."""
    head = git("rev-parse", main, cwd=root)
    if subprocess.run(["git", "merge-base", "--is-ancestor", head, tip], cwd=root).returncode == 0:
        return tip, []
    scratch = state_dir(root) / f"rebase-{ticket}"
    if scratch.exists():
        git("worktree", "remove", "--force", str(scratch), cwd=root, check=False)
        shutil.rmtree(scratch, ignore_errors=True)
    git("worktree", "add", "-q", "--detach", str(scratch), tip, cwd=root)
    try:
        r = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "rebase", "-q", head], cwd=scratch,
                           capture_output=True, text=True)
        if r.returncode != 0:
            files = M.conflicted_files(scratch) or ["(see git rebase)"]
            subprocess.run(["git", "rebase", "--abort"], cwd=scratch, capture_output=True)
            return "", files
        return git("rev-parse", "HEAD", cwd=scratch), []
    finally:
        git("worktree", "remove", "--force", str(scratch), cwd=root, check=False)
        shutil.rmtree(scratch, ignore_errors=True)


def gate(root: Path, cfg: dict, ticket: str, cand: str, log: Path, *, runner: GateRunner | None = None
         ) -> tuple[int, str]:
    """Run main's gate as ak-gate on `cand`; (exit code, last lines of the log)."""
    runner = runner or run_gate
    pid, main = clones.project(root), cfg_get(cfg, "project.main_branch", "main")
    clones.refresh_mirror(root, cfg, runner=lambda a: runner(["repo", *a]), tag="-gate")
    log.parent.mkdir(parents=True, exist_ok=True)
    ref = CANDIDATE + ticket
    git("update-ref", ref, cand, cwd=root)
    xfer = clones.xfer_dir()
    fd, name = tempfile.mkstemp(prefix=f"{pid}-gate-{ticket}-", suffix=".bundle", dir=xfer)
    os.close(fd)
    f = Path(name)
    try:
        old = os.umask(0o027)
        try:
            base = git("rev-parse", main, cwd=root)
            args = [ref] + ([f"^{base}"] if base != cand else [])
            git("bundle", "create", "-q", str(f), *args, cwd=root)
        finally:
            os.umask(old)
        os.chmod(f, 0o640)
        clones._share(f)
        setup = cfg_get(cfg, "commands.worktree_setup", "") or ""
        if setup and not trust.allowed(root, cfg, "commands.worktree_setup"):
            setup = ""
        cmd = cfg_get(cfg, "commands.gate", "") or ""
        gatescript.record(root, cfg, [cmd])        # the gate side runs its own copy (_run)
        mins = float(cfg_get(cfg, "commands.gate_timeout_min", 60) or 0)
        run_id = f"{ticket}-{os.urandom(4).hex()}"
        name = cfg_get(cfg, 'project.name', '') or root.name
        with slots.machine_gate(f"{name}: {log.stem}", on_wait=M._say_machine_wait, project=name, tickets=[ticket],
                                priority=M.gate_priority(root, [ticket])):   # queue time: the gate side's timer starts after
            r = runner(["run", pid, run_id, cand, str(f), str(int(mins * 60)), "--", setup, cmd],
                       log=log, timeout=(mins * 60 + 120) if mins else None)
        return r.returncode, _tail(log)
    finally:
        f.unlink(missing_ok=True)


def _remote_main(root: Path, cfg: dict, main: str) -> str:
    """PR mode: the PR targets the remote's main. Fetched by the owner into REMOTE_MAIN; local main if it fails."""
    remote = cfg_get(cfg, "merge.remote", "origin") or "origin"
    r = subprocess.run(["git", "fetch", "--quiet", remote, f"+refs/heads/{main}:{REMOTE_MAIN}"], cwd=root,
                       capture_output=True, text=True)
    return REMOTE_MAIN if r.returncode == 0 else main


def land(root: Path, ticket: str, *, cfg: dict | None = None, chat: bool = True, priority: int = 0,
         wait_max: float | None = None, gate_runner: GateRunner | None = None,
         agent_runner: clones.Runner | None = None) -> M.Result:
    """Land `ticket`'s clone branch on main through a gate run as ak-gate. `chat`: a chat asked (akd), so
    protected paths need the owner's signed approval even though this process is the owner."""
    cfg = cfg if cfg is not None else load_config(root)
    main = cfg_get(cfg, "project.main_branch", "main")
    why = M.is_frozen(root, ticket_branch(ticket))
    if why:
        return M.Result(M.FROZEN, f"merges are frozen: {why}")
    if not cfg_get(cfg, "commands.gate", ""):
        return M.Result(M.CANNOT, "no gate configured (commands.gate); the owner sets one")
    if not trust.allowed(root, cfg, "commands.gate"):
        return M.Result(M.CANNOT, trust.refusal("commands.gate"))
    pr = (cfg_get(cfg, "merge.mode", "local") or "local") == "pr"
    if pr and (why := M.pr_mode_problem(cfg, root)):
        return M.Result(M.CANNOT, why)
    if not clones.NAME.fullmatch(ticket):
        return M.Result(M.CANNOT, f"{ticket!r} is not a ticket id")
    try:
        ref = clones.bring_back(root, ticket, cfg, runner=agent_runner)
    except GitError as e:
        return M._report(root, ticket, M.Result(M.CANNOT, str(e)))
    if ref is None:
        return M.Result(M.CANNOT, f"nothing to merge: {ticket}'s clone has no commits beyond {main}")
    tip = git("rev-parse", ref, cwd=root)
    why = M.owner_problem(root, ticket, main, tip, chat=chat) or M.main_problem(root)
    if why:
        return M._report(root, ticket, M.Result(M.CANNOT, why))
    logs = state_dir(root) / "logs"
    stamp = time.strftime("%Y%m%d-%H%M%S")
    retries = int(cfg_get(cfg, "merge.rebase_retries", 2) or 0)
    fast = not pr and M.fast_lane(root, M.diff_names(root, main, tip))
    held = (M.land_lock(root) if fast else
            slots.acquire(root, "gate", cfg, priority=priority, label=f"merge {ticket}", wait_max=wait_max))
    with held:
        runs = secs = 0
        gated_on = None   # the main the last green gate run was on
        try:
            while True:
                if why := M.main_problem(root):
                    return M._report(root, ticket, M.Result(M.CANNOT, why, gate_runs=runs))
                base = _remote_main(root, cfg, main) if pr else main
                old = git("rev-parse", base, cwd=root)
                cand, files = rebase_candidate(root, tip, base, ticket)
                if files:
                    # the clone's main is the agent mirror's, refreshed only when a clone is made: bring it up
                    # to the main that conflicted, so `git rebase origin/main` there shows the same files
                    # (a stale mirror rebases cleanly and the merge conflicts again)
                    with contextlib.suppress(Exception):
                        clones.refresh_mirror(root, cfg, runner=agent_runner)
                    how = f"git fetch origin {main} && git rebase origin/{main}"
                    log_event(root, "conflict", ticket=ticket, files=files)
                    M.back_to_worker(root, ticket, main, files, rebase=how)
                    return M.Result(M.CONFLICT, M.conflict_message(main, files, rebase=how), conflicts=[ticket],
                                    gate_runs=runs)
                if cand == old:
                    return M.Result(M.CANNOT, f"nothing to merge: {ticket} has no commits beyond {main}")
                if not fast and not (gated_on and M.fast_lane_moved(root, gated_on, old,
                                                                    M.diff_paths(root, old, cand))):
                    t0 = time.monotonic()
                    glog = logs / f"gate-{ticket}-{stamp}.log"
                    rc, tail = gate(root, cfg, ticket, cand, glog, runner=gate_runner)
                    secs = round(time.monotonic() - t0)
                    runs += 1
                    if M.timed_out(rc, tail):
                        log_event(root, "gate_timeout", tickets=[ticket], secs=secs, log=str(glog), as_user=SS.GATE,
                                  load=round(os.getloadavg()[0], 1))
                        mins = float(cfg_get(cfg, "commands.gate_timeout_min", 60) or 0)
                        return M._report(root, ticket, M.Result(M.TIMEOUT, M.timeout_message(mins, glog),
                                                                gate_runs=runs))
                    if rc:
                        log_event(root, "gate_failed", tickets=[ticket], rc=rc, secs=secs, log=str(glog),
                                  as_user=SS.GATE)
                        return M._report(root, ticket, M.Result(
                            M.RED, f"gate failed ({rc}) after {secs}s, log {glog}:\n{tail}", failed=[ticket],
                            gate_runs=runs))
                    gated_on = old
                    if pr:   # the gated candidate goes to the ticket branch from the owner's repo; main never moves
                        git("update-ref", "-d", clones.INCOMING + ticket, cwd=root, check=False)
                        return M.open_pr(root, root, cfg, ticket, ticket_branch(ticket), main, cand, secs, runs,
                                         src=cand)
                try:
                    with contextlib.nullcontext() if fast else M.land_lock(root):
                        M.advance_main(root, main, cand, old)
                        ownerstate.record_main(root, cand)
                except GitError as e:
                    if git("rev-parse", main, cwd=root) != old and runs <= retries:
                        log_event(root, "rebase_retry", ticket=ticket, run=runs)
                        continue
                    return M._report(root, ticket, M.Result(M.CANNOT, str(e), gate_runs=runs))
                git("update-ref", "-d", clones.INCOMING + ticket, cwd=root, check=False)
                log_event(root, "merged", tickets=[ticket], head=cand, secs=secs, gate_runs=runs, as_user=SS.GATE,
                          fast_lane=fast)
                how = "fast lane: no gate, only fast-lane paths" if fast else f"gate as {SS.GATE}, {secs}s"
                msg = f"merged {ticket} -> {main} @ {cand[:9]} ({how})"
                if cfg_get(cfg, "merge.push", False):
                    from agentrykit import strict_push
                    msg += "; " + strict_push.push_main(root, cfg)
                return M._report(root, ticket, M.Result(M.OK, msg, merged=[ticket], gate_runs=runs, head=cand))
        finally:
            git("update-ref", "-d", CANDIDATE + ticket, cwd=root, check=False)


# ---------- gate side (`ak-gate-entry …`, runs as ak-gate)

def is_gate_user() -> bool:
    try:
        return pwd.getpwuid(os.getuid()).pw_name == SS.GATE
    except KeyError:
        return False


def _say(msg: str, code: int = 2) -> int:
    print(f"ak-gate-entry: {msg}", file=sys.stderr)
    return code


def gate_main(args: list[str]) -> int:
    """`repo head <pid> <main>`, `repo fetch <pid> <main> <bundle>`, `run <pid> <run-id> <sha> <bundle> <secs>
    -- <setup> <gate>`. Names are checked as in clones.agent_main, so nothing reaches outside ~/repos, ~/runs."""
    verb, rest = (args[0], args[1:]) if args else ("", [])
    try:
        if verb == "repo" and rest[:1] == ["head"] and len(rest) == 3 and all(clones.NAME.fullmatch(x) for x in rest[1:]):
            return clones.mirror_head(gate_mirror(rest[1]), rest[2])
        if verb == "repo" and rest[:1] == ["fetch"] and len(rest) == 4 \
                and all(clones.NAME.fullmatch(x) for x in rest[1:3]):
            return clones.mirror_fetch(gate_mirror(rest[1]), rest[2], rest[3])
        if verb == "run":
            return _run(rest)
    except clones.CloneError as e:
        return _say(f"{verb}: {e}", 1)
    return _say(f"bad arguments: {' '.join(args)[:80]!r}")


def _run(rest: list[str]) -> int:
    if len(rest) != 8 or rest[5] != "--":
        return _say("run: bad arguments")
    pid, run_id, sha, bundle, secs, _, setup, cmd = rest
    if not (clones.NAME.fullmatch(pid) and clones.NAME.fullmatch(run_id) and clones.SHA.fullmatch(sha)
            and secs.isdigit() and bundle.startswith("/") and bundle.endswith(".bundle") and cmd):
        return _say("run: bad arguments")
    mirror = gate_mirror(pid)
    if not mirror.is_dir():
        return _say("run: no gate mirror (the owner refreshes it first)", 1)
    runs = Path(GATE_HOME) / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    os.chmod(runs, 0o700)
    co = runs / run_id
    if co.exists():
        return _say("run: that run already exists", 1)
    try:
        clones._git("clone", "-q", "--shared", "--no-checkout", str(mirror), str(co))
        clones._git("fetch", "-q", "--no-tags", bundle, "+refs/agentrykit/candidate/*:refs/candidate/*", cwd=co)
        clones._git("checkout", "-q", "--detach", sha, cwd=co)
        if clones._git("rev-parse", "HEAD", cwd=co).stdout.strip() != sha:
            return _say("run: the checkout is not the candidate", 1)
        clones.identity(co, "gate")
        print(f"[ak] gate as {SS.GATE} in {co} on {sha[:12]}", flush=True)
        limit = int(secs) or None
        t0 = time.monotonic()
        for label, c in (("setup", setup), ("gate", cmd)):
            if not c:
                continue
            left = None if limit is None else max(1.0, limit - (time.monotonic() - t0))
            with gatescript.snapshot(c, co, runs) if label == "gate" else contextlib.nullcontext(c) as c:
                rc = _shell(c, co, left)
            if rc:
                print(f"[ak] {label} exited {rc}", flush=True)
                return rc
        return 0
    finally:
        shutil.rmtree(co, ignore_errors=True)


def _shell(cmd: str, cwd: Path, timeout: float | None) -> int:
    sys.stdout.flush()
    p = subprocess.Popen(cmd, shell=True, cwd=cwd, stdin=subprocess.DEVNULL, start_new_session=True)
    try:
        return p.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        p.wait()
        print(f"\n[ak] timed out after {timeout:.0f}s", flush=True)
        return TIMED_OUT
